from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from discovery.trends.config import TREND_WINDOWS, TrendConfig
from discovery.trends.types import TrendVideo
from discovery.timeutils import to_utc


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _r(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(float(value), digits)


def _median_optional(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _mean_optional(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _segment_stats(
    videos: list[TrendVideo],
    *,
    start: datetime,
    end: datetime,
    before_start: datetime,
    as_of: datetime,
) -> dict[str, object]:
    selected = [video for video in videos if start < video.published_at <= end]
    total = len(selected)
    channels = {video.channel_id for video in selected}
    channels_before = {
        video.channel_id for video in videos if video.published_at <= before_start
    }
    new_channels = channels - channels_before

    channel_counts = Counter(video.channel_id for video in selected)
    if total:
        max_channel_share = max(channel_counts.values()) / total
        channel_hhi = sum((count / total) ** 2 for count in channel_counts.values())
    else:
        max_channel_share = None
        channel_hhi = None

    evaluable_outliers = [video for video in selected if video.outlier is not None]
    outlier_count = sum(1 for video in selected if video.outlier is True)
    outlier_density = (
        outlier_count / len(evaluable_outliers) if evaluable_outliers else None
    )
    ages_hours = [
        (as_of - video.published_at).total_seconds() / 3600.0 for video in selected
    ]
    last_24h_share = (
        sum(1 for age in ages_hours if age <= 24.0) / total if total else None
    )

    format_distribution = dict(
        sorted(Counter(video.format or "unknown" for video in selected).items())
    )
    language_distribution = dict(
        sorted(Counter(video.language or "unknown" for video in selected).items())
    )

    return {
        "videos": total,
        "channels": len(channels),
        "new_channels": len(new_channels),
        "max_channel_share": _r(max_channel_share),
        "channel_hhi": _r(channel_hhi),
        "high_velocity_videos": sum(1 for video in selected if video.rapid_growth is True),
        "high_acceleration_videos": sum(
            1 for video in selected if video.accelerating is True
        ),
        "outlier_videos": outlier_count,
        "outlier_evaluable_videos": len(evaluable_outliers),
        "outlier_density": _r(outlier_density),
        "median_views_per_day": _r(
            _median_optional(
                [
                    float(video.views_per_day)
                    for video in selected
                    if video.views_per_day is not None
                ]
            )
        ),
        "median_velocity_per_hour": _r(
            _median_optional(
                [
                    float(video.velocity_per_hour)
                    for video in selected
                    if video.velocity_per_hour is not None
                ]
            )
        ),
        "mean_data_confidence": _r(
            _mean_optional([float(video.data_confidence) for video in selected])
        ),
        "median_age_hours": _r(_median_optional(ages_hours)),
        "last_24h_share": _r(last_24h_share),
        "format_distribution": format_distribution,
        "language_distribution": language_distribution,
    }


def compute_windows(
    videos: list[TrendVideo], *, as_of: datetime, config: TrendConfig
) -> dict[str, dict[str, object]]:
    """Compute current and previous equal-length windows for 24h, 7d and 30d."""

    as_of_utc = to_utc(as_of)
    result: dict[str, dict[str, object]] = {}
    for label, hours in TREND_WINDOWS:
        current_start = as_of_utc - timedelta(hours=hours)
        previous_start = current_start - timedelta(hours=hours)
        current = _segment_stats(
            videos,
            start=current_start,
            end=as_of_utc,
            before_start=current_start,
            as_of=as_of_utc,
        )
        previous = _segment_stats(
            videos,
            start=previous_start,
            end=current_start,
            before_start=previous_start,
            as_of=as_of_utc,
        )
        current_count = int(current["videos"])
        previous_count = int(previous["videos"])
        pub_growth = current_count - previous_count
        pub_growth_ratio = (
            pub_growth / previous_count if previous_count > 0 else None
        )
        window_days = hours / 24.0
        current_rate = current_count / window_days
        previous_rate = previous_count / window_days
        rate_change = current_rate - previous_rate
        rate_change_ratio = (
            rate_change / previous_rate if previous_rate > 0 else None
        )
        channel_growth = int(current["channels"]) - int(previous["channels"])
        channel_growth_ratio = (
            channel_growth / int(previous["channels"])
            if int(previous["channels"]) > 0
            else None
        )

        current_median = current["median_views_per_day"]
        previous_median = previous["median_views_per_day"]
        views_change: float | None = None
        views_change_ratio: float | None = None
        if isinstance(current_median, (int, float)) and isinstance(
            previous_median, (int, float)
        ):
            views_change = float(current_median) - float(previous_median)
            if float(previous_median) > 0:
                views_change_ratio = views_change / float(previous_median)

        current_velocity = current["median_velocity_per_hour"]
        previous_velocity = previous["median_velocity_per_hour"]
        velocity_change: float | None = None
        velocity_change_ratio: float | None = None
        if isinstance(current_velocity, (int, float)) and isinstance(
            previous_velocity, (int, float)
        ):
            velocity_change = float(current_velocity) - float(previous_velocity)
            if float(previous_velocity) > 0:
                velocity_change_ratio = velocity_change / float(previous_velocity)

        result[label] = {
            "window_hours": hours,
            "current": current,
            "previous": previous,
            "publication_growth": pub_growth,
            "publication_growth_ratio": _r(pub_growth_ratio),
            "publication_rate_per_day": _r(current_rate),
            "publication_rate_previous_per_day": _r(previous_rate),
            "publication_rate_change": _r(rate_change),
            "publication_rate_change_ratio": _r(rate_change_ratio),
            "channel_growth": channel_growth,
            "channel_growth_ratio": _r(channel_growth_ratio),
            "views_per_day_change": _r(views_change),
            "views_per_day_change_ratio": _r(views_change_ratio),
            "velocity_change": _r(velocity_change),
            "velocity_change_ratio": _r(velocity_change_ratio),
        }
    return result


@dataclass(frozen=True, slots=True)
class ComponentDetail:
    score: float | None
    detail: dict[str, object]


def content_growth_component(
    current: dict[str, object], previous: dict[str, object], config: TrendConfig
) -> ComponentDetail:
    current_count = int(current["videos"])
    previous_count = int(previous["videos"])
    growth_abs = current_count - previous_count
    growth_ratio = growth_abs / previous_count if previous_count > 0 else None
    if current_count == 0 and previous_count == 0:
        score = None
        basis = "no_publications_in_current_or_previous_window"
    elif current_count == 0:
        score = 0.0
        basis = "no_current_publications"
    elif previous_count == 0:
        score = 100.0 * current_count / (
            current_count + config.emergence_scale_publications
        )
        basis = "emergence_without_previous_publications"
    else:
        score = 50.0 + 50.0 * _clamp(growth_ratio or 0.0, -1.0, 1.0)
        basis = "relative_publication_growth"
    return ComponentDetail(
        score=_r(_clamp(score, 0.0, 100.0)) if score is not None else None,
        detail={
            "basis": basis,
            "current_videos": current_count,
            "previous_videos": previous_count,
            "growth_abs": growth_abs,
            "growth_ratio": _r(growth_ratio),
        },
    )


def view_growth_component(
    current: dict[str, object], previous: dict[str, object], config: TrendConfig
) -> ComponentDetail:
    current_median = current["median_views_per_day"]
    previous_median = previous["median_views_per_day"]
    if not isinstance(current_median, (int, float)) or not isinstance(
        previous_median, (int, float)
    ):
        score = None
        basis = "insufficient_median_views_per_day_history"
        change = None
        ratio = None
    else:
        current_median = float(current_median)
        previous_median = float(previous_median)
        change = current_median - previous_median
        ratio = change / previous_median if previous_median > 0 else None
        if previous_median > 0:
            score = 50.0 + 50.0 * _clamp((ratio or 0.0), -1.0, 1.0)
            basis = "relative_views_per_day_change"
        elif current_median > 0:
            score = 100.0 * current_median / (
                current_median + config.view_growth_scale_views_per_day
            )
            basis = "growth_from_zero_previous_median"
        else:
            score = 50.0
            basis = "both_medians_zero"
    return ComponentDetail(
        score=_r(_clamp(score, 0.0, 100.0)) if score is not None else None,
        detail={
            "basis": basis,
            "current_median_views_per_day": _r(
                float(current_median) if isinstance(current_median, (int, float)) else None
            ),
            "previous_median_views_per_day": _r(
                float(previous_median) if isinstance(previous_median, (int, float)) else None
            ),
            "change_abs": _r(change),
            "change_ratio": _r(ratio),
        },
    )


def channel_spread_component(
    current: dict[str, object], config: TrendConfig
) -> ComponentDetail:
    current_videos = int(current["videos"])
    if current_videos == 0:
        return ComponentDetail(
            score=0.0,
            detail={
                "basis": "no_current_publications",
                "current_videos": 0,
                "current_channels": 0,
                "new_channels": 0,
                "max_channel_share": None,
                "channel_hhi": None,
            },
        )
    channels = int(current["channels"])
    new_channels = int(current["new_channels"])
    hhi = float(current["channel_hhi"] or 0.0)
    channel_scale = min(1.0, channels / config.spread_channel_target)
    new_ratio = min(1.0, new_channels / channels) if channels else 0.0
    diversity = _clamp(1.0 - hhi, 0.0, 1.0)
    raw_weights = {
        "channels": float(config.spread_channels_weight),
        "new_channels": float(config.spread_new_channels_weight),
        "diversity": float(config.spread_diversity_weight),
    }
    total_weight = sum(raw_weights.values())
    weights = {name: value / total_weight for name, value in raw_weights.items()}
    score = 100.0 * (
        weights["channels"] * channel_scale
        + weights["new_channels"] * new_ratio
        + weights["diversity"] * diversity
    )
    return ComponentDetail(
        score=_r(_clamp(score, 0.0, 100.0)),
        detail={
            "basis": "independent_channel_spread",
            "current_videos": current_videos,
            "current_channels": channels,
            "new_channels": new_channels,
            "independence_ratio": _r(new_ratio),
            "channel_count_component": _r(channel_scale),
            "diversity_component": _r(diversity),
            "new_channel_component": _r(new_ratio),
            "channel_hhi": _r(hhi),
            "max_channel_share": current["max_channel_share"],
            "weights_used": weights,
        },
    )


def outlier_density_component(
    current: dict[str, object], config: TrendConfig
) -> ComponentDetail:
    evaluable = int(current["outlier_evaluable_videos"])
    density = current["outlier_density"]
    if evaluable == 0 or density is None:
        return ComponentDetail(
            score=None,
            detail={
                "basis": "no_evaluable_outlier_flags",
                "outlier_videos": int(current["outlier_videos"]),
                "outlier_evaluable_videos": evaluable,
                "outlier_density": None,
            },
        )
    score = 100.0 * min(1.0, float(density) / config.outlier_density_full)
    return ComponentDetail(
        score=_r(_clamp(score, 0.0, 100.0)),
        detail={
            "basis": "share_of_evaluable_videos_flagged_outlier",
            "outlier_videos": int(current["outlier_videos"]),
            "outlier_evaluable_videos": evaluable,
            "outlier_density": _r(float(density)),
            "full_density_target": config.outlier_density_full,
        },
    )


def recency_component(
    current: dict[str, object], config: TrendConfig
) -> ComponentDetail:
    current_videos = int(current["videos"])
    if current_videos == 0:
        return ComponentDetail(
            score=0.0,
            detail={
                "basis": "no_current_publications",
                "median_age_hours": None,
                "last_24h_share": None,
            },
        )
    median_age = current["median_age_hours"]
    last_24h_share = float(current["last_24h_share"] or 0.0)
    if not isinstance(median_age, (int, float)):
        return ComponentDetail(
            score=0.0,
            detail={
                "basis": "missing_publication_age",
                "median_age_hours": None,
                "last_24h_share": _r(last_24h_share),
            },
        )
    age_component = _clamp(
        1.0 - float(median_age) / config.primary_window_hours, 0.0, 1.0
    )
    share_weight = float(config.recency_24h_weight)
    score = 100.0 * (
        (1.0 - share_weight) * age_component + share_weight * last_24h_share
    )
    return ComponentDetail(
        score=_r(_clamp(score, 0.0, 100.0)),
        detail={
            "basis": "median_age_within_primary_window_and_24h_share",
            "median_age_hours": _r(float(median_age)),
            "last_24h_share": _r(last_24h_share),
            "age_component": _r(age_component),
            "last_24h_share_weight": share_weight,
            "primary_window_hours": config.primary_window_hours,
        },
    )


def data_confidence_component(
    current: dict[str, object], config: TrendConfig
) -> ComponentDetail:
    current_videos = int(current["videos"])
    mean_confidence = current["mean_data_confidence"]
    if current_videos == 0 or not isinstance(mean_confidence, (int, float)):
        return ComponentDetail(
            score=0.0,
            detail={
                "basis": "no_current_videos_with_confidence",
                "mean_video_confidence": None,
                "minimum_required": config.min_data_confidence,
            },
        )
    return ComponentDetail(
        score=_r(100.0 * _clamp(float(mean_confidence), 0.0, 1.0)),
        detail={
            "basis": "mean_analytics_data_confidence_of_current_window_videos",
            "mean_video_confidence": _r(float(mean_confidence)),
            "minimum_required": config.min_data_confidence,
        },
    )


@dataclass(frozen=True, slots=True)
class TrendScoreResult:
    trend_score: float | None
    status: str
    component_scores: dict[str, float | None]
    weights_used: dict[str, float]
    weights_declared: dict[str, float]
    explanation: dict[str, object]
    limitations: tuple[str, ...]


def compute_trend_score(
    windows: dict[str, dict[str, object]], config: TrendConfig
) -> TrendScoreResult:
    primary = windows[config.primary_window]
    current = primary["current"]
    previous = primary["previous"]
    current_30d = windows["30d"]["current"]
    previous_30d = windows["30d"]["previous"]

    details = {
        "content_growth": content_growth_component(current, previous, config),
        "view_growth": view_growth_component(current, previous, config),
        "channel_spread": channel_spread_component(current, config),
        "outlier_density": outlier_density_component(current, config),
        "recency": recency_component(current, config),
        "data_confidence": data_confidence_component(current, config),
    }
    scores = {name: component.score for name, component in details.items()}
    declared_weights = config.weight_map()
    limitations: list[str] = []

    current_count = int(current["videos"])
    previous_count = int(previous["videos"])
    if int(current["channels"]) < config.min_channels_per_trend:
        limitations.append("fewer_channels_than_minimum")
    if previous_count == 0 and current_count > 0:
        limitations.append("no_previous_primary_window")
    if scores["view_growth"] is None:
        limitations.append("insufficient_view_growth_history")
    if scores["outlier_density"] is None:
        limitations.append("outlier_baselines_unavailable")

    core_components = ("content_growth", "channel_spread", "recency", "data_confidence")
    mean_confidence = current["mean_data_confidence"]
    score_missing_reasons: list[str] = []
    if current_count == 0:
        score_missing_reasons.append("no_current_publications")
    if not isinstance(mean_confidence, (int, float)) or float(mean_confidence) < config.min_data_confidence:
        score_missing_reasons.append("low_data_confidence")
    for name in core_components:
        if scores[name] is None:
            score_missing_reasons.append(f"missing_{name}")
    for reason in score_missing_reasons:
        if reason not in limitations:
            limitations.append(reason)

    weights_used: dict[str, float] = {}
    weighted_terms: dict[str, float] = {}
    trend_score: float | None = None
    status = "insufficient_data"
    if not score_missing_reasons:
        available = [name for name, score in scores.items() if score is not None]
        missing_components = [name for name, score in scores.items() if score is None]
        total_weight = sum(declared_weights[name] for name in available)
        weights_used = {
            name: declared_weights[name] / total_weight for name in available
        }
        weighted_terms = {
            name: scores[name] * weights_used[name]  # type: ignore[operator]
            for name in available
        }
        trend_score = round(sum(weighted_terms.values()), 2)

        established_current = int(current_30d["videos"])
        established_previous = int(previous_30d["videos"])
        sustained_established = (
            established_current >= config.established_min_publications_30d
            and established_previous > 0
            and established_current
            >= config.established_min_retention_ratio * established_previous
            and trend_score >= config.established_min_score
        )
        if current_count < previous_count:
            status = "declining"
        elif previous_count == 0:
            status = "emerging"
        elif sustained_established:
            status = "established"
        elif (
            current_count > previous_count
            and trend_score >= config.growing_min_score
            and (scores["content_growth"] or 0.0) >= 50.0
        ):
            status = "growing"
        elif trend_score >= config.emerging_min_score:
            status = (
                "established"
                if established_current >= config.established_min_publications_30d
                and established_previous > 0
                else "emerging"
            )
        else:
            status = "declining"
        missing_components = [name for name, score in scores.items() if score is None]
    else:
        missing_components = [name for name, score in scores.items() if score is None]
        if current_count == 0:
            limitations.append("current_window_empty")

    component_explanations: dict[str, object] = {}
    for name, component in details.items():
        weight_used = weights_used.get(name, 0.0)
        component_explanations[name] = {
            "score": component.score,
            "weight_declared": round(declared_weights[name], 6),
            "weight_used": round(weight_used, 6),
            "weighted_points": (
                round(weighted_terms[name], 4) if name in weighted_terms else None
            ),
            **component.detail,
        }

    if trend_score is None:
        summary = (
            "Trend Score not calculated: insufficient input data ("
            + ", ".join(dict.fromkeys(score_missing_reasons or ["unknown_reason"]))
            + ")"
        )
    else:
        summary = (
            f"Trend Score {trend_score:.2f}/100, status {status}; "
            f"primary window {config.primary_window}"
        )

    explanation: dict[str, object] = {
        "summary": summary,
        "method": (
            "Weighted average of normalized 0-100 components; optional components with "
            "missing history are omitted and weights renormalized; core components "
            "(content_growth, channel_spread, recency, data_confidence) are required."
        ),
        "primary_window": config.primary_window,
        "primary_window_hours": config.primary_window_hours,
        "components": component_explanations,
        "weights_declared": {name: round(value, 6) for name, value in declared_weights.items()},
        "weights_used": {name: round(value, 6) for name, value in weights_used.items()},
        "missing_components": missing_components,
        "score_missing_reasons": list(dict.fromkeys(score_missing_reasons)),
        "state_logic": {
            "status": status,
            "current_videos": current_count,
            "previous_videos": previous_count,
            "current_30d_videos": int(current_30d["videos"]),
            "previous_30d_videos": int(previous_30d["videos"]),
            "thresholds": {
                "emerging_min_score": config.emerging_min_score,
                "growing_min_score": config.growing_min_score,
                "established_min_score": config.established_min_score,
                "established_min_publications_30d": config.established_min_publications_30d,
                "established_min_retention_ratio": config.established_min_retention_ratio,
                "min_data_confidence": config.min_data_confidence,
            },
        },
        "limitations": limitations,
    }
    return TrendScoreResult(
        trend_score=trend_score,
        status=status,
        component_scores={name: _r(score, 2) for name, score in scores.items()},
        weights_used=weights_used,
        weights_declared=declared_weights,
        explanation=explanation,
        limitations=tuple(dict.fromkeys(limitations)),
    )


def compute_group_metrics(
    videos: list[TrendVideo], *, as_of: datetime, config: TrendConfig
) -> dict[str, object]:
    """Compute flat persisted trend metrics, windows, components and explanation."""

    windows = compute_windows(videos, as_of=as_of, config=config)
    score = compute_trend_score(windows, config)
    primary = windows[config.primary_window]
    current = primary["current"]
    previous = primary["previous"]

    return {
        "status": score.status,
        "trend_score": score.trend_score,
        "content_growth_score": score.component_scores["content_growth"],
        "view_growth_score": score.component_scores["view_growth"],
        "channel_spread_score": score.component_scores["channel_spread"],
        "outlier_density_score": score.component_scores["outlier_density"],
        "recency_score": score.component_scores["recency"],
        "data_confidence_score": score.component_scores["data_confidence"],
        "components": score.component_scores,
        "weights": {
            "declared": {
                name: round(value, 6) for name, value in score.weights_declared.items()
            },
            "used": {name: round(value, 6) for name, value in score.weights_used.items()},
        },
        "explanation": score.explanation,
        "limitations": list(score.limitations),
        "videos_count": int(current["videos"]),
        "total_videos": len(videos),
        "channels_count": int(current["channels"]),
        "total_channels": len({video.channel_id for video in videos}),
        "new_channels_count": int(current["new_channels"]),
        "publication_growth": primary["publication_growth"],
        "publication_growth_ratio": primary["publication_growth_ratio"],
        "publication_rate_per_day": primary["publication_rate_per_day"],
        "publication_rate_change": primary["publication_rate_change"],
        "publication_rate_change_ratio": primary["publication_rate_change_ratio"],
        "channel_growth": primary["channel_growth"],
        "channel_growth_ratio": primary["channel_growth_ratio"],
        "median_views_per_day": current["median_views_per_day"],
        "median_views_per_day_change": primary["views_per_day_change"],
        "median_views_per_day_change_ratio": primary["views_per_day_change_ratio"],
        "median_velocity_per_hour": current["median_velocity_per_hour"],
        "median_velocity_change": primary["velocity_change"],
        "median_velocity_change_ratio": primary["velocity_change_ratio"],
        "high_velocity_count": int(current["high_velocity_videos"]),
        "high_acceleration_count": int(current["high_acceleration_videos"]),
        "outlier_count": int(current["outlier_videos"]),
        "outlier_density": current["outlier_density"],
        "format_distribution": current["format_distribution"],
        "language_distribution": current["language_distribution"],
        "windows": windows,
    }
