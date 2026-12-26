from __future__ import annotations

import math
from datetime import datetime, timedelta

from discovery.opportunities.config import OpportunityConfig
from discovery.opportunities.types import (
    ChannelObservation,
    ComponentResult,
    OpportunityVideo,
    VideoSnapshotObservation,
)
from discovery.opportunities.utils import (
    as_float,
    as_int,
    clamp,
    iso,
    median_optional,
    normalized_weights,
    r,
    saturating_score,
)
from discovery.timeutils import to_utc

SNAPSHOT_SCORES = (0.0, 0.25, 0.5, 0.7, 0.85, 1.0)


def _window_pair(
    windows: dict[str, object], label: str
) -> tuple[dict[str, object], dict[str, object]]:
    window = windows.get(label)
    if not isinstance(window, dict):
        return {}, {}
    current = window.get("current")
    previous = window.get("previous")
    return (
        current if isinstance(current, dict) else {},
        previous if isinstance(previous, dict) else {},
    )


def _direction(current: float | None, previous: float | None) -> int | None:
    if current is None or previous is None:
        return None
    if current > previous:
        return 1
    if current < previous:
        return -1
    return 0


def _publication_direction(current: dict[str, object], previous: dict[str, object]) -> int | None:
    cur = as_int(current.get("videos")) or 0
    prev = as_int(previous.get("videos")) or 0
    if cur == 0 and prev == 0:
        return None
    if cur > prev:
        return 1
    if cur < prev:
        return -1
    return 0


# ------------------------------------------------------------------ A. Momentum


def compute_trend_momentum(
    trend_row: dict[str, object],
    *,
    videos: list[OpportunityVideo],
    windows: dict[str, object],
    as_of: datetime,
    primary_window_label: str,
    primary_window_hours: float,
    config: OpportunityConfig,
) -> ComponentResult:
    cfg = config
    as_of_utc = to_utc(as_of)
    current, previous = _window_pair(windows, primary_window_label)
    if not current and not previous:
        current, previous = _window_pair(windows, "7d")
        primary_window_hours = 168.0

    trend_score = as_float(trend_row.get("trend_score"))
    if trend_score is not None:
        trend_score = clamp(trend_score, 0.0, 100.0)

    cur_pub = as_int(current.get("videos")) or 0
    prev_pub = as_int(previous.get("videos")) or 0
    publication_score: float | None
    publication_ratio: float | None = None
    pub_basis: str
    if cur_pub == 0 and prev_pub == 0:
        publication_score = None
        pub_basis = "no_publications_in_current_or_previous_window"
    elif cur_pub == 0:
        publication_score = 0.0
        publication_ratio = -1.0
        pub_basis = "no_current_publications"
    elif prev_pub == 0:
        publication_score = saturating_score(cur_pub, cfg.momentum_emergence_scale_publications)
        pub_basis = "emergence_without_previous_publications"
    else:
        publication_ratio = (cur_pub - prev_pub) / prev_pub
        publication_score = 50.0 + 50.0 * clamp(publication_ratio, -1.0, 1.0)
        pub_basis = "relative_publication_growth"

    cur_views = as_float(current.get("median_views_per_day"))
    prev_views = as_float(previous.get("median_views_per_day"))
    view_ratio: float | None = None
    view_score: float | None = None
    view_basis = "insufficient_views_per_day_history"
    if cur_views is not None and prev_views is not None:
        if prev_views > 0:
            view_ratio = (cur_views - prev_views) / prev_views
            view_score = 50.0 + 50.0 * clamp(view_ratio, -1.0, 1.0)
            view_basis = "relative_median_views_per_day_change"
        elif cur_views > 0:
            view_score = saturating_score(
                cur_views, cfg.momentum_view_growth_scale_views_per_day
            )
            view_basis = "growth_from_zero_previous_median"
        else:
            view_score = 50.0
            view_basis = "both_medians_zero"

    cur_velocity = as_float(current.get("median_velocity_per_hour"))
    velocity_score: float | None = None
    if cur_velocity is not None:
        velocity_score = min(
            100.0,
            saturating_score(max(0.0, cur_velocity), cfg.momentum_velocity_target_per_hour),
        )

    current_start = as_of_utc - timedelta(hours=primary_window_hours)
    current_videos = [
        video
        for video in videos
        if current_start < to_utc(video.published_at) <= as_of_utc
    ]
    directions = [
        video.acceleration_direction
        for video in current_videos
        if video.acceleration_direction in {"accelerating", "decelerating", "stable"}
    ]
    accelerating_count = sum(1 for item in directions if item == "accelerating")
    decelerating_count = sum(1 for item in directions if item == "decelerating")
    stable_count = sum(1 for item in directions if item == "stable")
    acceleration_score: float | None = None
    if directions:
        acceleration_score = clamp(
            50.0
            + 50.0
            * (accelerating_count - decelerating_count)
            / len(directions),
            0.0,
            100.0,
        )

    recency_score = as_float(trend_row.get("recency_score"))
    if recency_score is not None:
        recency_score = clamp(recency_score, 0.0, 100.0)

    subscores: dict[str, float | None] = {
        "trend_score": trend_score,
        "publication_change": publication_score,
        "view_change": view_score,
        "velocity": velocity_score,
        "acceleration": acceleration_score,
        "recency": recency_score,
    }
    declared = {
        "trend_score": float(cfg.momentum_weight_trend_score),
        "publication_change": float(cfg.momentum_weight_publication_change),
        "view_change": float(cfg.momentum_weight_view_change),
        "velocity": float(cfg.momentum_weight_velocity),
        "acceleration": float(cfg.momentum_weight_acceleration),
        "recency": float(cfg.momentum_weight_recency),
    }
    total_declared = sum(declared.values())
    declared_normalized = {
        name: value / total_declared for name, value in declared.items()
    }
    available = {name for name, value in subscores.items() if value is not None}
    used = normalized_weights(declared_normalized, available)
    details: dict[str, object] = {
        "primary_window": primary_window_label,
        "primary_window_hours": primary_window_hours,
        "subscores": {name: r(value) for name, value in subscores.items()},
        "weights_declared": {name: r(value, 6) for name, value in declared_normalized.items()},
        "weights_used": {name: r(value, 6) for name, value in used.items()},
        "inputs": {
            "trend_score": r(trend_score),
            "current_publications": cur_pub,
            "previous_publications": prev_pub,
            "publication_growth_ratio": r(publication_ratio),
            "publication_basis": pub_basis,
            "current_median_views_per_day": r(cur_views),
            "previous_median_views_per_day": r(prev_views),
            "views_change_ratio": r(view_ratio),
            "views_basis": view_basis,
            "current_median_velocity_per_hour": r(cur_velocity),
            "velocity_target_per_hour": cfg.momentum_velocity_target_per_hour,
            "acceleration_evaluable_videos": len(directions),
            "accelerating_videos": accelerating_count,
            "decelerating_videos": decelerating_count,
            "stable_videos": stable_count,
            "recency_score": r(recency_score),
        },
        "why_these_signals": (
            "Trend Score is treated as one aggregate baseline; publication change "
            "(second derivative of output), median view change, velocity level, "
            "acceleration breadth and recency are added because the aggregate alone "
            "does not distinguish accelerating trends from stale high-volume ones."
        ),
    }
    if cur_pub == 0:
        return ComponentResult(
            name="trend_momentum",
            score=None,
            basis="no_current_publications",
            details=details,
            missing_reason="no_current_publications",
        )
    if not used:
        return ComponentResult(
            name="trend_momentum",
            score=None,
            basis="no_momentum_signals",
            details=details,
            missing_reason="no_momentum_signals",
        )
    score = sum(float(subscores[name]) * used[name] for name in used)  # type: ignore[arg-type]
    return ComponentResult(
        name="trend_momentum",
        score=round(clamp(score, 0.0, 100.0), 4),
        basis="weighted_momentum_subscores_renormalized",
        details=details,
    )


# --------------------------------------------------------------- C. Newcomers


def _eligible_newcomer_views_dynamics(
    videos: list[OpportunityVideo],
    eligible_channel_ids: set[str],
    *,
    as_of: datetime,
    window_hours: float,
) -> dict[str, object]:
    current_start = as_of - timedelta(hours=window_hours)
    previous_start = current_start - timedelta(hours=window_hours)
    current = [
        float(video.views_per_day)
        for video in videos
        if video.channel_id in eligible_channel_ids
        and video.views_per_day is not None
        and current_start < to_utc(video.published_at) <= as_of
    ]
    previous = [
        float(video.views_per_day)
        for video in videos
        if video.channel_id in eligible_channel_ids
        and video.views_per_day is not None
        and previous_start < to_utc(video.published_at) <= current_start
    ]
    current_median = median_optional(current)
    previous_median = median_optional(previous)
    ratio: float | None = None
    score: float | None = None
    if current_median is not None and previous_median is not None and previous_median > 0:
        ratio = (current_median - previous_median) / previous_median
        score = 50.0 + 50.0 * clamp(ratio, -1.0, 1.0)
    return {
        "current_median_views_per_day": r(current_median),
        "previous_median_views_per_day": r(previous_median),
        "views_dynamics_ratio": r(ratio),
        "views_dynamics_score": r(score),
    }


def compute_newcomer_success(
    videos: list[OpportunityVideo],
    newcomer_stats: dict[str, object],
    *,
    as_of: datetime,
    window_hours: float,
    config: OpportunityConfig,
) -> ComponentResult:
    cfg = config
    categories = newcomer_stats.get("categories")
    categories = categories if isinstance(categories, dict) else {}
    eligible_categories = ("verified_new", "small_channel")

    def category_value(name: str, field: str) -> int:
        item = categories.get(name)
        if not isinstance(item, dict):
            return 0
        return int(as_int(item.get(field)) or 0)

    channel_count = sum(category_value(name, "channels") for name in eligible_categories)
    video_count = sum(category_value(name, "videos") for name in eligible_categories)
    evaluable_videos = sum(
        category_value(name, "outlier_evaluable_videos") for name in eligible_categories
    )
    outlier_videos = sum(
        category_value(name, "outlier_videos") for name in eligible_categories
    )
    evaluable_channels = sum(
        category_value(name, "channels_with_evaluable_videos") for name in eligible_categories
    )
    successful_channels = sum(
        category_value(name, "successful_channels") for name in eligible_categories
    )
    repeat_success_channels = sum(
        category_value(name, "repeat_success_channels") for name in eligible_categories
    )

    classifications = newcomer_stats.get("classifications")
    classifications = classifications if isinstance(classifications, dict) else {}
    eligible_channel_ids = {
        channel_id
        for channel_id, item in classifications.items()
        if isinstance(item, dict) and item.get("category") in eligible_categories
    }
    dynamics = _eligible_newcomer_views_dynamics(
        videos,
        eligible_channel_ids,
        as_of=as_of,
        window_hours=window_hours,
    )

    outlier_rate = outlier_videos / evaluable_videos if evaluable_videos > 0 else None
    successful_channel_share = (
        successful_channels / evaluable_channels if evaluable_channels > 0 else None
    )
    repeat_success_share = (
        repeat_success_channels / evaluable_channels if evaluable_channels > 0 else None
    )

    subscores: dict[str, float | None] = {
        "successful_channel_share": (
            100.0
            * min(1.0, successful_channel_share / cfg.newcomer_target_successful_channel_share)
            if successful_channel_share is not None
            else None
        ),
        "outlier_rate": (
            100.0 * min(1.0, outlier_rate / cfg.newcomer_target_success_rate)
            if outlier_rate is not None
            else None
        ),
        "repeat_success": (
            100.0
            * min(1.0, repeat_success_share / cfg.newcomer_target_repeat_success_share)
            if repeat_success_share is not None
            else None
        ),
        "view_dynamics": as_float(dynamics["views_dynamics_score"]),
        "presence": (
            100.0 * min(1.0, channel_count / cfg.newcomer_target_channels)
            if channel_count > 0
            else 0.0
        ),
    }
    declared = {
        "successful_channel_share": float(cfg.newcomer_weight_successful_channel_share),
        "outlier_rate": float(cfg.newcomer_weight_outlier_rate),
        "repeat_success": float(cfg.newcomer_weight_repeat_success),
        "view_dynamics": float(cfg.newcomer_weight_view_dynamics),
        "presence": float(cfg.newcomer_weight_presence),
    }
    total_declared = sum(declared.values())
    declared_normalized = {
        name: value / total_declared for name, value in declared.items()
    }
    available = {name for name, value in subscores.items() if value is not None}
    # Performance evidence is required; mere channel presence is not success.
    performance_available = any(
        subscores[name] is not None
        for name in ("successful_channel_share", "outlier_rate", "repeat_success")
    )
    used = normalized_weights(declared_normalized, available) if performance_available else {}

    details: dict[str, object] = {
        "categories_used": list(eligible_categories),
        "categories_excluded_from_component": ["recently_observed", "unknown"],
        "category_stats": {name: categories.get(name) for name in ("verified_new", "small_channel", "recently_observed", "unknown")},
        "per_category": {
            name: {
                "channels": category_value(name, "channels"),
                "videos": category_value(name, "videos"),
                "evaluable_videos": category_value(name, "outlier_evaluable_videos"),
                "outlier_videos": category_value(name, "outlier_videos"),
                "evaluable_channels": category_value(
                    name, "channels_with_evaluable_videos"
                ),
                "successful_channels": category_value(name, "successful_channels"),
                "repeat_success_channels": category_value(
                    name, "repeat_success_channels"
                ),
                "outlier_rate": (
                    categories.get(name, {}).get("outlier_rate")
                    if isinstance(categories.get(name), dict)
                    else None
                ),
                "successful_channel_share": (
                    categories.get(name, {}).get("successful_channel_share")
                    if isinstance(categories.get(name), dict)
                    else None
                ),
                "repeat_success_share": (
                    categories.get(name, {}).get("repeat_success_share")
                    if isinstance(categories.get(name), dict)
                    else None
                ),
            }
            for name in eligible_categories
        },
        "aggregate_note": (
            "verified_new and small_channel remain separate in Newcomer Analysis; "
            "this component aggregates their separate performance signals only."
        ),
        "eligible_channels": channel_count,
        "eligible_videos": video_count,
        "evaluable_videos": evaluable_videos,
        "outlier_videos": outlier_videos,
        "evaluable_channels": evaluable_channels,
        "successful_channels": successful_channels,
        "repeat_success_channels": repeat_success_channels,
        "outlier_rate": r(outlier_rate),
        "successful_channel_share": r(successful_channel_share),
        "repeat_success_share": r(repeat_success_share),
        "views_dynamics": dynamics,
        "subscores": {name: r(value) for name, value in subscores.items()},
        "weights_declared": {name: r(value, 6) for name, value in declared_normalized.items()},
        "weights_used": {name: r(value, 6) for name, value in used.items()},
        "targets": {
            "channels": cfg.newcomer_target_channels,
            "outlier_rate": cfg.newcomer_target_success_rate,
            "successful_channel_share": cfg.newcomer_target_successful_channel_share,
            "repeat_success_share": cfg.newcomer_target_repeat_success_share,
            "repeat_success_min_videos": cfg.repeat_success_min_videos,
        },
    }
    if channel_count == 0:
        return ComponentResult(
            name="newcomer_success",
            score=None,
            basis="no_verified_new_or_small_channels",
            details=details,
            missing_reason="no_verified_new_or_small_channels",
        )
    if not performance_available:
        return ComponentResult(
            name="newcomer_success",
            score=None,
            basis="newcomer_performance_unavailable",
            details=details,
            missing_reason="newcomer_performance_unavailable",
        )
    score = sum(float(subscores[name]) * used[name] for name in used)  # type: ignore[arg-type]
    return ComponentResult(
        name="newcomer_success",
        score=round(clamp(score, 0.0, 100.0), 4),
        basis="verified_new_and_small_channel_success_separately_then_combined",
        details=details,
    )


# ---------------------------------------------------------- D. Entry accessibility


def compute_entry_accessibility(
    videos: list[OpportunityVideo],
    newcomer_stats: dict[str, object],
    *,
    windows: dict[str, object],
    primary_window_label: str,
    config: OpportunityConfig,
) -> ComponentResult:
    cfg = config
    total_videos = len(videos)
    known_durations = [
        int(video.duration_seconds)
        for video in videos
        if isinstance(video.duration_seconds, int)
        and not isinstance(video.duration_seconds, bool)
        and video.duration_seconds > 0
    ]
    median_duration = median_optional([float(value) for value in known_durations])
    duration_score: float | None = None
    if median_duration is not None:
        comfortable = cfg.entry_comfortable_duration_seconds
        zero = cfg.entry_zero_accessibility_duration_seconds
        if median_duration <= comfortable:
            duration_score = 100.0
        elif median_duration >= zero:
            duration_score = 0.0
        else:
            duration_score = 100.0 * (zero - median_duration) / (zero - comfortable)

    short_count = sum(1 for video in videos if video.format == "short_candidate")
    long_count = sum(1 for video in videos if video.format == "long_form")
    unknown_format_count = sum(
        1 for video in videos if video.format not in {"short_candidate", "long_form"}
    )
    known_format_count = short_count + long_count
    shorts_share = short_count / known_format_count if known_format_count else None
    long_form_share = long_count / known_format_count if known_format_count else None
    format_focus_score: float | None = None
    format_diversity_score: float | None = None
    if known_format_count > 0:
        format_focus_score = 100.0 * max(shorts_share or 0.0, long_form_share or 0.0)
        shares = [value for value in (shorts_share, long_form_share) if value is not None and value > 0]
        if len(shares) <= 1:
            format_diversity_score = 0.0
        else:
            entropy = -sum(value * math.log(value) for value in shares)
            format_diversity_score = 100.0 * clamp(entropy / math.log(2.0), 0.0, 1.0)

    current, _ = _window_pair(windows, primary_window_label)
    if not current:
        current, _ = _window_pair(windows, "7d")
    window = windows.get(primary_window_label)
    window_hours = as_float(window.get("window_hours")) if isinstance(window, dict) else None
    current_videos = as_int(current.get("videos")) or 0
    cadence_rate: float | None = None
    if window_hours is not None and window_hours > 0 and current:
        cadence_rate = current_videos / (window_hours / 24.0)
    cadence_score: float | None = None
    if cadence_rate is not None:
        cadence_score = 100.0 * clamp(
            1.0 - cadence_rate / cfg.entry_cadence_barrier_per_day, 0.0, 1.0
        )

    categories = newcomer_stats.get("categories")
    categories = categories if isinstance(categories, dict) else {}

    def category_value(name: str, field: str) -> int:
        item = categories.get(name)
        if not isinstance(item, dict):
            return 0
        return int(as_int(item.get(field)) or 0)

    eligible_channels = sum(
        category_value(name, "channels") for name in ("verified_new", "small_channel")
    )
    evaluable_channels = sum(
        category_value(name, "channels_with_evaluable_videos")
        for name in ("verified_new", "small_channel")
    )
    successful_small_channels = sum(
        category_value(name, "successful_channels")
        for name in ("verified_new", "small_channel")
    )
    small_channel_success_score: float | None = None
    if eligible_channels > 0 and evaluable_channels > 0:
        small_channel_success_score = 100.0 * min(
            1.0,
            successful_small_channels / cfg.entry_target_successful_small_channels,
        )

    subscores: dict[str, float | None] = {
        "duration": duration_score,
        "format_focus": format_focus_score,
        "format_diversity": format_diversity_score,
        "cadence": cadence_score,
        "small_channel_success": small_channel_success_score,
    }
    declared = {
        "duration": float(cfg.entry_weight_duration),
        "format_focus": float(cfg.entry_weight_format_focus),
        "format_diversity": float(cfg.entry_weight_format_diversity),
        "cadence": float(cfg.entry_weight_cadence),
        "small_channel_success": float(cfg.entry_weight_small_channel_success),
    }
    total_declared = sum(declared.values())
    declared_normalized = {
        name: value / total_declared for name, value in declared.items()
    }
    available = {name for name, value in subscores.items() if value is not None}
    used = normalized_weights(declared_normalized, available)

    limitations = [
        "production_complexity_unknown",
        "production_cost_not_inferred_from_title_or_tags",
    ]
    if small_channel_success_score is None:
        limitations.append("successful_small_channels_data_unavailable")
    if median_duration is None:
        limitations.append("duration_metadata_unavailable")
    if known_format_count == 0:
        limitations.append("format_metadata_unavailable")

    details: dict[str, object] = {
        "production_complexity": "unknown",
        "production_complexity_note": (
            "Only observable metadata (format, duration, cadence, format mix, "
            "successful small authors) is used. Equipment/production cost cannot "
            "be established from title, tags or metadata and is not inferred."
        ),
        "video_count": total_videos,
        "format_distribution": {
            "short_candidate": short_count,
            "long_form": long_count,
            "unknown": unknown_format_count,
        },
        "shorts_share": r(shorts_share),
        "long_form_share": r(long_form_share),
        "unknown_format_share": r(unknown_format_count / total_videos if total_videos else None),
        "shorts_format_is_duration_heuristic": True,
        "median_duration_seconds": r(median_duration),
        "duration_known_videos": len(known_durations),
        "comfortable_duration_seconds": cfg.entry_comfortable_duration_seconds,
        "zero_accessibility_duration_seconds": cfg.entry_zero_accessibility_duration_seconds,
        "publication_rate_per_day": r(cadence_rate),
        "cadence_barrier_per_day": cfg.entry_cadence_barrier_per_day,
        "successful_small_or_new_channels": successful_small_channels,
        "eligible_small_or_new_channels": eligible_channels,
        "evaluable_small_or_new_channels": evaluable_channels,
        "subscores": {name: r(value) for name, value in subscores.items()},
        "weights_declared": {name: r(value, 6) for name, value in declared_normalized.items()},
        "weights_used": {name: r(value, 6) for name, value in used.items()},
        "limitations": limitations,
    }
    if not used:
        return ComponentResult(
            name="entry_accessibility",
            score=None,
            basis="no_entry_accessibility_signals",
            details=details,
            missing_reason="no_entry_accessibility_signals",
        )
    score = sum(float(subscores[name]) * used[name] for name in used)  # type: ignore[arg-type]
    return ComponentResult(
        name="entry_accessibility",
        score=round(clamp(score, 0.0, 100.0), 4),
        basis="observable_metadata_accessibility_no_production_cost_inference",
        details=details,
    )


# ----------------------------------------------------------- E. Market stability


def compute_market_stability(
    videos: list[OpportunityVideo],
    *,
    windows: dict[str, object],
    as_of: datetime,
    primary_window_label: str,
    primary_window_hours: float,
    config: OpportunityConfig,
) -> ComponentResult:
    cfg = config
    as_of_utc = to_utc(as_of)
    window_labels = ("24h", "7d", "30d")
    window_details: dict[str, object] = {}
    positive = 0
    negative = 0
    neutral = 0
    known = 0
    previous_activity_count = 0
    current_activity_count = 0
    for label in window_labels:
        current, previous = _window_pair(windows, label)
        pub_dir = _publication_direction(current, previous)
        views_dir = _direction(
            as_float(current.get("median_views_per_day")),
            as_float(previous.get("median_views_per_day")),
        )
        both_missing = pub_dir is None and views_dir is None
        signal = (pub_dir or 0) + (views_dir or 0)
        direction: str | None
        if both_missing:
            direction = None
        elif signal > 0:
            direction = "positive"
            positive += 1
            known += 1
        elif signal < 0:
            direction = "negative"
            negative += 1
            known += 1
        else:
            direction = "neutral"
            neutral += 1
            known += 1
        cur_pub = as_int(current.get("videos")) or 0
        prev_pub = as_int(previous.get("videos")) or 0
        previous_activity_count += prev_pub
        current_activity_count += cur_pub
        window_details[label] = {
            "current_publications": cur_pub,
            "previous_publications": prev_pub,
            "publication_direction": pub_dir,
            "current_median_views_per_day": r(as_float(current.get("median_views_per_day"))),
            "previous_median_views_per_day": r(as_float(previous.get("median_views_per_day"))),
            "views_direction": views_dir,
            "current_median_velocity_per_hour": r(
                as_float(current.get("median_velocity_per_hour"))
            ),
            "publication_growth_ratio": r(as_float(None if not isinstance(windows.get(label), dict) else windows[label].get("publication_growth_ratio"))),
            "views_change_ratio": r(as_float(None if not isinstance(windows.get(label), dict) else windows[label].get("views_per_day_change_ratio"))),
            "velocity_change_ratio": r(as_float(None if not isinstance(windows.get(label), dict) else windows[label].get("velocity_change_ratio"))),
            "direction": direction,
        }

    consistency_score: float | None = None
    if known > 0:
        consistency_score = 100.0 * clamp(
            0.5 + 0.5 * (positive - negative) / known, 0.0, 1.0
        )

    cur30, prev30 = _window_pair(windows, "30d")
    cur30_pub = as_int(cur30.get("videos")) or 0
    prev30_pub = as_int(prev30.get("videos")) or 0
    cur30_views = as_float(cur30.get("median_views_per_day"))
    prev30_views = as_float(prev30.get("median_views_per_day"))
    retention_score: float | None = None
    publication_retention: float | None = None
    views_retention: float | None = None
    if prev30_pub > 0:
        publication_retention = clamp(cur30_pub / prev30_pub, 0.0, 1.0)
    elif cur30_pub > 0:
        publication_retention = cur30_pub / (
            cur30_pub + cfg.stability_emergence_scale_publications
        )
    elif cur30 or prev30:
        publication_retention = 0.0
    if prev30_views is not None and prev30_views > 0 and cur30_views is not None:
        views_retention = clamp(cur30_views / prev30_views, 0.0, 1.0)
    if publication_retention is not None and views_retention is not None:
        retention_score = 100.0 * (0.6 * publication_retention + 0.4 * views_retention)
    elif publication_retention is not None:
        retention_score = 100.0 * publication_retention

    # Fade risk components: high = evidence of rapid decay.
    cur24, prev24 = _window_pair(windows, "24h")
    cur24_pub = as_int(cur24.get("videos")) or 0
    prev24_pub = as_int(prev24.get("videos")) or 0
    recent_slowdown: float | None = None
    if prev24_pub > 0:
        recent_slowdown = max(0.0, min(1.0, (prev24_pub - cur24_pub) / prev24_pub))

    primary_window = windows.get(primary_window_label)
    primary_window_dict = primary_window if isinstance(primary_window, dict) else {}
    pub_change_ratio = as_float(primary_window_dict.get("publication_rate_change_ratio"))
    publication_decline: float | None = None
    if pub_change_ratio is not None:
        publication_decline = min(1.0, max(0.0, -pub_change_ratio))

    velocity_change_ratio = as_float(primary_window_dict.get("velocity_change_ratio"))
    velocity_decline: float | None = None
    if velocity_change_ratio is not None:
        velocity_decline = min(1.0, max(0.0, -velocity_change_ratio))
    else:
        current_start = as_of_utc - timedelta(hours=primary_window_hours)
        current_directions = [
            video.acceleration_direction
            for video in videos
            if current_start < to_utc(video.published_at) <= as_of_utc
            and video.acceleration_direction in {"accelerating", "decelerating", "stable"}
        ]
        if current_directions:
            decelerating = sum(1 for item in current_directions if item == "decelerating")
            velocity_decline = decelerating / len(current_directions)

    rate_slowdown: float | None = None
    if cur30 and primary_window_dict:
        hours_30 = as_float((windows.get("30d") or {}).get("window_hours")) if isinstance(windows.get("30d"), dict) else None
        hours_primary = as_float(primary_window_dict.get("window_hours")) or primary_window_hours
        if hours_30 and hours_30 > 0 and hours_primary > 0:
            rate_30 = cur30_pub / (hours_30 / 24.0)
            rate_primary = (as_int(primary_window_dict.get("current", {}).get("videos")) or 0) / (
                hours_primary / 24.0
            )
            if rate_30 > 0:
                rate_slowdown = max(0.0, min(1.0, (rate_30 - rate_primary) / rate_30))
            elif cur30_pub == 0 and prev30_pub == 0:
                rate_slowdown = None

    fade_subscores: dict[str, float | None] = {
        "recent_24h_slowdown": recent_slowdown,
        "publication_decline": publication_decline,
        "velocity_decline": velocity_decline,
        "rate_slowdown_30d_vs_primary": rate_slowdown,
    }
    fade_declared = {
        "recent_24h_slowdown": float(cfg.stability_fade_weight_recent),
        "publication_decline": float(cfg.stability_fade_weight_publication),
        "velocity_decline": float(cfg.stability_fade_weight_velocity),
        "rate_slowdown_30d_vs_primary": float(cfg.stability_fade_weight_rate_slowdown),
    }
    fade_total = sum(fade_declared.values())
    fade_normalized = {name: value / fade_total for name, value in fade_declared.items()}
    fade_available = {
        name for name, value in fade_subscores.items() if value is not None
    }
    fade_used = normalized_weights(fade_normalized, fade_available)
    fade_risk: float | None = None
    non_fade_score: float | None = None
    if fade_used:
        fade_risk = sum(
            float(fade_subscores[name]) * fade_used[name]  # type: ignore[arg-type]
            for name in fade_used
        )
        non_fade_score = 100.0 * (1.0 - clamp(fade_risk, 0.0, 1.0))

    subscores: dict[str, float | None] = {
        "consistency": consistency_score,
        "retention_30d": retention_score,
        "non_fade": non_fade_score,
    }
    declared = {
        "consistency": float(cfg.stability_weight_consistency),
        "retention_30d": float(cfg.stability_weight_retention_30d),
        "non_fade": float(cfg.stability_weight_non_fade),
    }
    total_declared = sum(declared.values())
    declared_normalized = {
        name: value / total_declared for name, value in declared.items()
    }
    available = {name for name, value in subscores.items() if value is not None}
    used = normalized_weights(declared_normalized, available)
    limitations: list[str] = []
    no_previous_activity = previous_activity_count == 0
    if no_previous_activity:
        limitations.append("no_previous_window_activity")
        if current_activity_count > 0:
            limitations.append("history_limited_to_current_activity")
    severe_fade_cap_applied = False
    details: dict[str, object] = {
        "windows": window_details,
        "window_directions": {
            "positive": positive,
            "negative": negative,
            "neutral": neutral,
            "known": known,
        },
        "retention_30d": {
            "current_publications": cur30_pub,
            "previous_publications": prev30_pub,
            "publication_retention": r(publication_retention),
            "current_median_views_per_day": r(cur30_views),
            "previous_median_views_per_day": r(prev30_views),
            "views_retention": r(views_retention),
        },
        "fade_risk_subscores": {name: r(value) for name, value in fade_subscores.items()},
        "fade_risk_weights_declared": {name: r(value, 6) for name, value in fade_normalized.items()},
        "fade_risk_weights_used": {name: r(value, 6) for name, value in fade_used.items()},
        "fade_risk": r(fade_risk),
        "subscores": {name: r(value) for name, value in subscores.items()},
        "weights_declared": {name: r(value, 6) for name, value in declared_normalized.items()},
        "weights_used": {name: r(value, 6) for name, value in used.items()},
        "previous_window_activity": previous_activity_count,
        "current_window_activity": current_activity_count,
        "emerging_without_history": no_previous_activity,
        "no_history_cap": cfg.stability_no_history_cap if no_previous_activity else None,
        "severe_fade_threshold": cfg.stability_severe_fade_threshold,
        "severe_fade_cap_applied": severe_fade_cap_applied,
        "limitations": list(limitations),
    }
    if not used:
        return ComponentResult(
            name="market_stability",
            score=None,
            basis="no_stability_signals",
            details=details,
            missing_reason="no_stability_signals",
        )
    score = sum(float(subscores[name]) * used[name] for name in used)  # type: ignore[arg-type]
    if no_previous_activity:
        score = min(score, cfg.stability_no_history_cap)
    if (
        fade_risk is not None
        and non_fade_score is not None
        and fade_risk >= cfg.stability_severe_fade_threshold
        and score > non_fade_score
    ):
        score = non_fade_score
        severe_fade_cap_applied = True
        details["severe_fade_cap_applied"] = True
        if "severe_fade_risk_cap_applied" not in details["limitations"]:
            details["limitations"].append("severe_fade_risk_cap_applied")
    return ComponentResult(
        name="market_stability",
        score=round(clamp(score, 0.0, 100.0), 4),
        basis="multi_window_consistency_retention_and_fade_risk",
        details=details,
    )


# ------------------------------------------------------------- F. Data confidence


def compute_data_confidence(
    videos: list[OpportunityVideo],
    snapshots_by_video: dict[str, list[VideoSnapshotObservation]],
    channels: dict[str, ChannelObservation],
    *,
    windows: dict[str, object],
    as_of: datetime,
    config: OpportunityConfig,
) -> ComponentResult:
    cfg = config
    as_of_utc = to_utc(as_of)
    video_count = len(videos)
    if video_count == 0:
        details = {
            "confidence_score": 0.0,
            "components": {},
            "raw_score": 0.0,
            "cap": 0.0,
            "caps": [{"reason": "no_videos", "cap": 0.0}],
            "reasons": ["no_videos"],
            "limitations": ["no_videos"],
        }
        return ComponentResult(
            name="data_confidence",
            score=0.0,
            basis="no_videos",
            details=details,
            missing_reason=None,
        )

    selected_video_ids = {video.video_id for video in videos}
    filtered: dict[str, list[VideoSnapshotObservation]] = {}
    for video_id, observations in snapshots_by_video.items():
        if video_id not in selected_video_ids:
            continue
        points = [
            VideoSnapshotObservation(
                snapshot_id=int(point.snapshot_id),
                captured_at=to_utc(point.captured_at),
                view_count=point.view_count,
            )
            for point in observations
            if to_utc(point.captured_at) <= as_of_utc
        ]
        points.sort(key=lambda point: (point.captured_at, point.snapshot_id))
        filtered[video_id] = points

    view_counts: list[int] = []
    span_hours: list[float] = []
    videos_with_two = 0
    total_view_obs = 0
    latest_snapshot_at: datetime | None = None
    for video in videos:
        points = filtered.get(video.video_id, [])
        if points and (latest_snapshot_at is None or points[-1].captured_at > latest_snapshot_at):
            latest_snapshot_at = points[-1].captured_at
        view_points = [point for point in points if point.view_count is not None]
        count = len(view_points)
        view_counts.append(count)
        total_view_obs += count
        if count >= 2:
            videos_with_two += 1
            span_hours.append(
                (view_points[-1].captured_at - view_points[0].captured_at).total_seconds()
                / 3600.0
            )
        else:
            span_hours.append(0.0)

    mean_observation_component = sum(
        SNAPSHOT_SCORES[min(count, len(SNAPSHOT_SCORES) - 1)] for count in view_counts
    ) / video_count
    observation_coverage = min(1.0, total_view_obs / (2.0 * video_count))
    observations_score = 0.6 * mean_observation_component + 0.4 * observation_coverage

    latest_age_hours: float | None = None
    freshness_score = 0.0
    if latest_snapshot_at is not None:
        latest_age_hours = max(
            0.0, (as_of_utc - latest_snapshot_at).total_seconds() / 3600.0
        )
        freshness_score = clamp(
            1.0 - latest_age_hours / cfg.confidence_stale_after_hours, 0.0, 1.0
        )

    span_score = clamp(
        (sum(span_hours) / video_count) / cfg.confidence_observation_span_target_hours,
        0.0,
        1.0,
    )
    prev30, prev7, prev24 = _window_pair(windows, "30d")[1], _window_pair(windows, "7d")[1], _window_pair(windows, "24h")[1]
    prev30_pub = as_int(prev30.get("videos")) or 0
    prev7_pub = as_int(prev7.get("videos")) or 0
    prev24_pub = as_int(prev24.get("videos")) or 0
    if prev30_pub > 0 and prev7_pub > 0:
        window_history_score = 1.0
    elif prev30_pub > 0 or prev7_pub > 0:
        window_history_score = 0.6
    elif prev24_pub > 0:
        window_history_score = 0.3
    else:
        window_history_score = 0.0
    history_score = 0.5 * span_score + 0.5 * window_history_score

    distinct_channels = sorted(
        {video.channel_id for video in videos if video.channel_id is not None}
    )
    channels_score = min(1.0, len(distinct_channels) / cfg.confidence_channel_target)

    metadata_fields_known = 0
    metadata_fields_total = video_count * 6
    metadata_snapshot_known = 0
    for video in videos:
        if video.metadata_snapshot_id is not None:
            metadata_snapshot_known += 1
        metadata_fields_known += int(video.format in {"short_candidate", "long_form"})
        metadata_fields_known += int(
            isinstance(video.duration_seconds, int)
            and not isinstance(video.duration_seconds, bool)
            and video.duration_seconds > 0
        )
        metadata_fields_known += int(bool(video.channel_id))
        metadata_fields_known += int(bool(video.title))
        metadata_fields_known += int(
            bool(video.default_language or video.default_audio_language)
        )
        metadata_fields_known += int(bool(video.category_id))
    metadata_score = metadata_fields_known / metadata_fields_total

    channel_snapshot_coverage = 0.0
    channel_creation_coverage = 0.0
    if distinct_channels:
        snapshots_known = 0
        creation_known = 0
        for channel_id in distinct_channels:
            observation = channels.get(channel_id)
            if observation is not None and (
                observation.latest_snapshot_at is not None
                and to_utc(observation.latest_snapshot_at) <= as_of_utc
            ):
                snapshots_known += 1
            if observation is not None:
                row_visible = observation.row_created_at is None or to_utc(observation.row_created_at) <= as_of_utc
                creation_visible = (
                    observation.published_at is not None
                    and to_utc(observation.published_at) <= as_of_utc
                )
                if row_visible and creation_visible:
                    creation_known += 1
        channel_snapshot_coverage = snapshots_known / len(distinct_channels)
        channel_creation_coverage = creation_known / len(distinct_channels)
    channel_data_score = 0.5 * channel_snapshot_coverage + 0.5 * channel_creation_coverage

    outlier_evaluable = sum(1 for video in videos if video.outlier is not None)
    confidence_known = sum(1 for video in videos if video.data_confidence is not None)
    evaluability_score = 0.5 * (
        outlier_evaluable / video_count + confidence_known / video_count
    )

    components = {
        "observations": observations_score,
        "freshness": freshness_score,
        "history": history_score,
        "channels": channels_score,
        "metadata": metadata_score,
        "channel_data": channel_data_score,
        "evaluability": evaluability_score,
    }
    declared = {
        "observations": float(cfg.confidence_weight_observations),
        "freshness": float(cfg.confidence_weight_freshness),
        "history": float(cfg.confidence_weight_history),
        "channels": float(cfg.confidence_weight_channels),
        "metadata": float(cfg.confidence_weight_metadata),
        "channel_data": float(cfg.confidence_weight_channel_data),
        "evaluability": float(cfg.confidence_weight_evaluability),
    }
    total_weight = sum(declared.values())
    weights_used = {name: value / total_weight for name, value in declared.items()}
    raw_score = sum(components[name] * weights_used[name] for name in components)

    caps: list[dict[str, object]] = []
    if total_view_obs == 0:
        caps.append(
            {"reason": "no_view_observations", "cap": cfg.confidence_cap_no_observations}
        )
    elif total_view_obs < 2:
        caps.append(
            {
                "reason": "insufficient_observations",
                "cap": cfg.confidence_cap_insufficient_observations,
            }
        )
    elif videos_with_two / video_count < cfg.confidence_min_two_snapshot_share:
        caps.append(
            {
                "reason": "partial_observation_depth",
                "cap": cfg.confidence_cap_partial_observation_depth,
            }
        )
    if latest_age_hours is not None and latest_age_hours > cfg.confidence_stale_after_hours:
        caps.append(
            {"reason": "stale_snapshots", "cap": cfg.confidence_cap_stale_snapshots}
        )
    if metadata_score < cfg.confidence_low_metadata_threshold:
        caps.append(
            {"reason": "missing_metadata", "cap": cfg.confidence_cap_missing_metadata}
        )
    if len(distinct_channels) < cfg.confidence_required_channels:
        caps.append(
            {
                "reason": "few_independent_channels",
                "cap": cfg.confidence_cap_few_independent_channels,
            }
        )
    if prev30_pub == 0 and prev7_pub == 0 and prev24_pub == 0:
        caps.append(
            {"reason": "limited_history", "cap": cfg.confidence_cap_limited_history}
        )
    if distinct_channels and channel_snapshot_coverage == 0:
        caps.append(
            {
                "reason": "missing_channel_snapshots",
                "cap": cfg.confidence_cap_missing_channel_snapshots,
            }
        )
    if distinct_channels and channel_creation_coverage == 0:
        caps.append(
            {
                "reason": "missing_channel_creation_dates",
                "cap": cfg.confidence_cap_missing_channel_creation_dates,
            }
        )

    cap = min([1.0, *[float(item["cap"]) for item in caps]])
    score = round(clamp(min(raw_score, cap), 0.0, 1.0), 4)
    reasons = [str(item["reason"]) for item in caps]
    limitations = list(reasons)
    if not caps:
        limitations = []

    details: dict[str, object] = {
        "confidence_score": score,
        "components": {name: r(value) for name, value in components.items()},
        "weights_used": {name: r(value, 6) for name, value in weights_used.items()},
        "raw_score": r(raw_score),
        "cap": r(cap),
        "caps": caps,
        "reasons": reasons,
        "limitations": list(limitations),
        "inputs": {
            "video_count": video_count,
            "total_view_observations": total_view_obs,
            "videos_with_two_view_observations": videos_with_two,
            "mean_view_observations_per_video": r(total_view_obs / video_count),
            "observation_span_target_hours": cfg.confidence_observation_span_target_hours,
            "latest_snapshot_at": iso(latest_snapshot_at),
            "latest_snapshot_age_hours": r(latest_age_hours),
            "stale_after_hours": cfg.confidence_stale_after_hours,
            "metadata_fields_known": metadata_fields_known,
            "metadata_fields_total": metadata_fields_total,
            "metadata_snapshot_coverage": r(metadata_snapshot_known / video_count),
            "channels": len(distinct_channels),
            "channel_target": cfg.confidence_channel_target,
            "channel_snapshot_coverage": r(channel_snapshot_coverage),
            "channel_creation_date_coverage": r(channel_creation_coverage),
            "previous_window_publications": {
                "24h": prev24_pub,
                "7d": prev7_pub,
                "30d": prev30_pub,
            },
            "outlier_evaluable_videos": outlier_evaluable,
            "videos_with_data_confidence": confidence_known,
            "observed_snapshot_ids": sorted(
                point.snapshot_id
                for points in filtered.values()
                for point in points
            ),
        },
    }
    return ComponentResult(
        name="data_confidence",
        score=round(score * 100.0, 4),
        basis="weighted_data_quality_with_caps",
        details=details,
    )
