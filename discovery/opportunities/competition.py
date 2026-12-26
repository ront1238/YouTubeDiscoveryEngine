from __future__ import annotations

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
    median_optional,
    normalized_weights,
    r,
)
from discovery.timeutils import to_utc


def hhi_metrics(view_totals: dict[str, float]) -> dict[str, object]:
    """Return raw and normalized Herfindahl-Hirschman index by channel views.

    Only channels with a known positive view total participate. Unknown views
    are never replaced with zeros. A single known channel has HHI = 1 and
    normalized HHI = 1; perfectly even views across n channels give 0.
    """

    positive = {
        channel_id: float(total)
        for channel_id, total in view_totals.items()
        if isinstance(total, (int, float))
        and not isinstance(total, bool)
        and total > 0
    }
    total_views = sum(positive.values())
    n = len(positive)
    if total_views <= 0 or n == 0:
        return {
            "total_known_views": total_views if total_views > 0 else 0.0,
            "channels_with_known_views": 0,
            "hhi_views": None,
            "hhi_views_normalized": None,
            "effective_channels": None,
        }
    shares = {channel_id: total / total_views for channel_id, total in positive.items()}
    hhi = sum(share * share for share in shares.values())
    if n == 1:
        normalized = 1.0
    else:
        normalized = (hhi - 1.0 / n) / (1.0 - 1.0 / n)
    return {
        "total_known_views": total_views,
        "channels_with_known_views": n,
        "shares": shares,
        "hhi_views": hhi,
        "hhi_views_normalized": clamp(normalized, 0.0, 1.0),
        "effective_channels": 1.0 / hhi if hhi > 0 else None,
    }


def compute_period_views(
    snapshots_by_video: dict[str, list[VideoSnapshotObservation]],
    video_ids: list[str],
    *,
    as_of: datetime,
    config: OpportunityConfig,
) -> dict[str, dict[str, object]]:
    """Compute comparable views gained inside one common window ending at as_of.

    Lifetime view counters are never used as period views. For each video:

    - if there is a view-known snapshot at or before ``window_start`` and a later
      view-known snapshot up to ``as_of``, the delta is a full-window gain;
    - otherwise two view-known snapshots inside the window are used and their
      delta is normalized to the full window length (if enabled);
    - if counters decrease, the span is too short, or there are fewer than two
      observations, period views are unknown (the video is omitted, never
      replaced with zero or lifetime views).
    """

    as_of_utc = to_utc(as_of)
    window_hours = float(config.competition_views_window_days) * 24.0
    window_start = as_of_utc - timedelta(hours=window_hours)
    min_span_hours = float(config.competition_min_views_span_hours)
    result: dict[str, dict[str, object]] = {}
    for video_id in video_ids:
        raw_points = snapshots_by_video.get(video_id) or []
        points = sorted(
            (
                (
                    to_utc(point.captured_at),
                    int(point.snapshot_id),
                    int(point.view_count),
                )
                for point in raw_points
                if point.view_count is not None
                and to_utc(point.captured_at) <= as_of_utc
            ),
            key=lambda item: (item[0], item[1]),
        )
        if len(points) < 2:
            continue
        latest = points[-1]
        if latest[0] <= window_start:
            continue

        baseline_candidates = [point for point in points if point[0] <= window_start]
        baseline = baseline_candidates[-1] if baseline_candidates else None
        if (
            baseline is not None
            and latest[0] > baseline[0]
            and latest[2] >= baseline[2]
        ):
            raw_delta = latest[2] - baseline[2]
            result[video_id] = {
                "period_views": float(raw_delta),
                "raw_views_delta": raw_delta,
                "method": "full_window",
                "span_hours": window_hours,
                "baseline_snapshot_id": baseline[1],
                "latest_snapshot_id": latest[1],
                "latest_views": latest[2],
            }
            continue

        window_points = [point for point in points if point[0] >= window_start]
        if len(window_points) < 2:
            continue
        first, last = window_points[0], window_points[-1]
        if last[2] < first[2] or last[0] <= first[0]:
            continue
        span_hours = (last[0] - first[0]).total_seconds() / 3600.0
        if span_hours < min_span_hours:
            continue
        raw_delta = last[2] - first[2]
        if config.competition_normalize_partial_views:
            period_views = float(raw_delta) * (window_hours / span_hours)
            method = "normalized_partial_span"
        else:
            period_views = float(raw_delta)
            method = "partial_span"
        result[video_id] = {
            "period_views": period_views,
            "raw_views_delta": raw_delta,
            "method": method,
            "span_hours": span_hours,
            "baseline_snapshot_id": first[1],
            "latest_snapshot_id": last[1],
            "latest_views": last[2],
        }
    return result


class CompetitionAnalyzer:
    """Competition analysis for one trend using only data available at as_of."""

    def __init__(self, config: OpportunityConfig | None = None) -> None:
        self.config = config or OpportunityConfig()

    def analyze(
        self,
        videos: list[OpportunityVideo],
        channels: dict[str, ChannelObservation],
        newcomer_stats: dict[str, object],
        *,
        as_of: datetime,
        primary_window: dict[str, object],
        publication_rate_per_day: float | None = None,
        publication_rate_change_ratio: float | None = None,
        snapshots_by_video: dict[str, list[VideoSnapshotObservation]] | None = None,
    ) -> ComponentResult:
        cfg = self.config
        classifications = newcomer_stats.get("classifications") or {}
        classifications = classifications if isinstance(classifications, dict) else {}

        total_videos = len(videos)
        videos_with_channel = [video for video in videos if video.channel_id]
        videos_without_channel = total_videos - len(videos_with_channel)
        period_views = compute_period_views(
            snapshots_by_video or {},
            [video.video_id for video in videos],
            as_of=as_of,
            config=cfg,
        )

        publication_counts: dict[str, int] = {}
        views_by_channel: dict[str, float] = {}
        channel_known_view_videos: dict[str, int] = {}
        channel_view_values: dict[str, list[float]] = {}
        channel_lifetime_views: dict[str, int] = {}
        for video in videos_with_channel:
            assert video.channel_id is not None
            publication_counts[video.channel_id] = (
                publication_counts.get(video.channel_id, 0) + 1
            )
            if video.latest_views is not None:
                channel_lifetime_views[video.channel_id] = (
                    channel_lifetime_views.get(video.channel_id, 0)
                    + int(video.latest_views)
                )
            period = period_views.get(video.video_id)
            if period is not None:
                views = float(period["period_views"])
                views_by_channel[video.channel_id] = (
                    views_by_channel.get(video.channel_id, 0.0) + views
                )
                channel_known_view_videos[video.channel_id] = (
                    channel_known_view_videos.get(video.channel_id, 0) + 1
                )
                channel_view_values.setdefault(video.channel_id, []).append(views)

        channel_ids = sorted(publication_counts)
        channel_count = len(channel_ids)
        total_period_views = sum(views_by_channel.values())
        period_view_videos_total = sum(channel_known_view_videos.values())
        period_views_values = [
            float(period["period_views"]) for period in period_views.values()
        ]
        method_counts: dict[str, int] = {}
        for period in period_views.values():
            method = str(period.get("method") or "unknown")
            method_counts[method] = method_counts.get(method, 0) + 1

        hhi = hhi_metrics(views_by_channel)
        shares = hhi.pop("shares", {}) or {}
        hhi_raw = as_float(hhi.get("hhi_views"))
        hhi_normalized = as_float(hhi.get("hhi_views_normalized"))

        publication_shares_sorted = sorted(publication_counts.values(), reverse=True)
        top3_publication_count = sum(publication_shares_sorted[:3])
        top3_publication_share = (
            top3_publication_count / len(videos_with_channel)
            if videos_with_channel
            else None
        )
        view_totals_sorted = sorted(views_by_channel.values(), reverse=True)
        top3_views = sum(view_totals_sorted[:3])
        top3_views_share = (
            top3_views / total_period_views if total_period_views > 0 else None
        )

        # Lifetime latest snapshots remain available only as a descriptive
        # diagnostic; they never feed concentration/HHI/top-3 view shares.
        lifetime_views_values = [
            int(video.latest_views)
            for video in videos
            if video.latest_views is not None
        ]
        median_lifetime_views_per_video = median_optional(
            [float(value) for value in lifetime_views_values]
        )
        median_period_views_per_video = median_optional(period_views_values)

        channel_rows: list[dict[str, object]] = []
        for channel_id in channel_ids:
            observation = channels.get(channel_id) or ChannelObservation(channel_id=channel_id)
            classification = classifications.get(channel_id) or {}
            view_total = views_by_channel.get(channel_id)
            view_share = shares.get(channel_id) if total_period_views > 0 else None
            lifetime_total = channel_lifetime_views.get(channel_id)
            period_known_videos = channel_known_view_videos.get(channel_id, 0)
            pubs = publication_counts[channel_id]
            channel_rows.append(
                {
                    "channel_id": channel_id,
                    "videos": pubs,
                    "publication_share": r(pubs / len(videos_with_channel))
                    if videos_with_channel
                    else None,
                    "known_view_videos": period_known_videos,
                    "period_view_videos": period_known_videos,
                    "total_known_views": r(view_total) if view_total is not None else None,
                    "period_views": r(view_total) if view_total is not None else None,
                    "view_share": r(view_share) if isinstance(view_share, (int, float)) else None,
                    "lifetime_known_views": lifetime_total,
                    "median_views": r(
                        median_optional(
                            [
                                float(v)
                                for v in channel_view_values.get(channel_id, [])
                            ]
                        )
                    ),
                    "median_lifetime_views": r(
                        median_optional(
                            [
                                float(video.latest_views)
                                for video in videos_with_channel
                                if video.channel_id == channel_id
                                and video.latest_views is not None
                            ]
                        )
                    ),
                    "subscriber_count": observation.subscriber_count,
                    "channel_snapshot_at": observation.latest_snapshot_at.isoformat()
                    if observation.latest_snapshot_at
                    else None,
                    "channel_snapshot_id": observation.latest_snapshot_id,
                    "channel_metadata_snapshot_id": observation.metadata_snapshot_id,
                    "channel_metadata_snapshot_at": observation.metadata_snapshot_at.isoformat()
                    if observation.metadata_snapshot_at
                    else None,
                    "total_channel_views": observation.total_views,
                    "subscriber_growth_abs": observation.subscriber_growth_abs,
                    "subscriber_growth_ratio": r(observation.subscriber_growth_ratio),
                    "total_views_growth_abs": observation.total_views_growth_abs,
                    "total_views_growth_ratio": r(observation.total_views_growth_ratio),
                    "channel_category": classification.get("category")
                    if isinstance(classification, dict)
                    else None,
                }
            )
        channel_rows.sort(
            key=lambda row: (
                row.get("period_views") is not None,
                -float(row.get("period_views") or 0.0),
                -int(row.get("videos") or 0),
                str(row.get("channel_id") or ""),
            ),
            reverse=True,
        )

        current = primary_window.get("current") if isinstance(primary_window, dict) else {}
        previous = primary_window.get("previous") if isinstance(primary_window, dict) else {}
        current = current if isinstance(current, dict) else {}
        previous = previous if isinstance(previous, dict) else {}
        window_hours = as_float(primary_window.get("window_hours")) if isinstance(primary_window, dict) else None
        current_videos = as_int(current.get("videos")) or 0
        current_channels = as_int(current.get("channels")) or 0
        previous_channels = as_int(previous.get("channels")) or 0
        new_channels_current = as_int(current.get("new_channels")) or 0
        new_channels_previous = as_int(previous.get("new_channels")) or 0
        if publication_rate_per_day is None and window_hours and window_hours > 0:
            publication_rate_per_day = current_videos / (window_hours / 24.0)
        if publication_rate_change_ratio is None and isinstance(primary_window, dict):
            publication_rate_change_ratio = as_float(
                primary_window.get("publication_rate_change_ratio")
            )
        new_channel_ratio = (
            new_channels_current / current_channels if current_channels > 0 else None
        )

        small_channels_count = as_int(
            newcomer_stats.get("category_counts", {}).get("small_channel")
            if isinstance(newcomer_stats.get("category_counts"), dict)
            else 0
        ) or 0
        verified_new_count = as_int(
            newcomer_stats.get("category_counts", {}).get("verified_new")
            if isinstance(newcomer_stats.get("category_counts"), dict)
            else 0
        ) or 0
        recently_observed_count = as_int(
            newcomer_stats.get("category_counts", {}).get("recently_observed")
            if isinstance(newcomer_stats.get("category_counts"), dict)
            else 0
        ) or 0

        declared_weights = {
            "hhi": float(cfg.competition_weight_hhi),
            "top3_views": float(cfg.competition_weight_top3_views),
            "top3_publications": float(cfg.competition_weight_top3_publications),
            "publication_volume": float(cfg.competition_weight_publication_volume),
            "channel_count": float(cfg.competition_weight_channel_count),
            "rate_growth": float(cfg.competition_weight_rate_growth),
        }
        total_declared = sum(declared_weights.values())
        declared_normalized = {
            name: value / total_declared for name, value in declared_weights.items()
        }

        pressure_subscores: dict[str, float | None] = {
            "hhi": (
                100.0 * clamp(hhi_normalized, 0.0, 1.0)
                if hhi_normalized is not None
                else None
            ),
            "top3_views": (
                100.0 * clamp(top3_views_share, 0.0, 1.0)
                if top3_views_share is not None
                else None
            ),
            "top3_publications": (
                100.0 * clamp(top3_publication_share, 0.0, 1.0)
                if top3_publication_share is not None
                else None
            ),
            "publication_volume": (
                100.0
                * min(
                    1.0,
                    float(publication_rate_per_day) / cfg.competition_full_publication_rate_per_day,
                )
                if publication_rate_per_day is not None
                else None
            ),
            "channel_count": (
                100.0
                * min(1.0, channel_count / cfg.competition_full_channel_count)
                if channel_count > 0
                else None
            ),
            "rate_growth": (
                100.0 * min(1.0, float(publication_rate_change_ratio))
                if publication_rate_change_ratio is not None
                and publication_rate_change_ratio > 0
                else (
                    0.0
                    if publication_rate_change_ratio is not None
                    else None
                )
            ),
        }
        available = {
            name for name, value in pressure_subscores.items() if value is not None
        }
        used_weights = normalized_weights(declared_normalized, available)
        pressure: float | None
        if used_weights:
            pressure = sum(
                float(pressure_subscores[name]) * used_weights[name]  # type: ignore[arg-type]
                for name in used_weights
            )
        else:
            pressure = None

        limitations: list[str] = []
        if top3_views_share is None or hhi_normalized is None:
            limitations.append("view_concentration_unavailable_no_period_view_history")
        if total_videos and period_view_videos_total < total_videos:
            limitations.append("period_views_missing_for_some_videos")
        if method_counts.get("normalized_partial_span", 0) > 0:
            limitations.append("period_views_normalized_from_partial_span")
        if not any(
            observation.latest_snapshot_id is not None for observation in channels.values()
        ):
            limitations.append("channel_snapshots_missing_small_channel_count_not_substituted")
        if channel_count < cfg.confidence_required_channels:
            limitations.append("few_independent_channels")

        details: dict[str, object] = {
            "definitions": {
                "component_direction": "higher component score = more favourable for a new channel",
                "competition_pressure": "0 = open, 100 = saturated/competitive",
                "views_basis": (
                    "views gained inside the same configurable window ending at as_of; "
                    "lifetime latest_views are never used for shares/HHI"
                ),
                "views_window_days": cfg.competition_views_window_days,
                "views_method": (
                    "baseline snapshot <= window_start to latest snapshot <= as_of; "
                    "otherwise delta of two snapshots inside the window normalized to "
                    "full window length"
                ),
            },
            "channel_count": channel_count,
            "independent_authors": channel_count,
            "video_count": total_videos,
            "videos_with_channel": len(videos_with_channel),
            "videos_without_channel": videos_without_channel,
            "views_window_days": cfg.competition_views_window_days,
            "videos_with_known_views": period_view_videos_total,
            "period_views_known_videos": period_view_videos_total,
            "period_views_coverage": r(
                period_view_videos_total / total_videos if total_videos else None
            ),
            "period_views_method_counts": method_counts,
            "total_period_views": r(total_period_views),
            "top3_publication_count": top3_publication_count,
            "top3_publication_share": r(top3_publication_share),
            "top3_views_count": r(top3_views),
            "top3_views_share": r(top3_views_share),
            "hhi_views": r(hhi_raw, 6),
            "hhi_views_normalized": r(hhi_normalized, 6),
            "channels_with_known_views": hhi.get("channels_with_known_views"),
            "effective_channels_by_views": r(as_float(hhi.get("effective_channels")), 4),
            "median_views_per_video": r(median_lifetime_views_per_video),
            "median_lifetime_views_per_video": r(median_lifetime_views_per_video),
            "median_period_views_per_video": r(median_period_views_per_video),
            "views_distribution": {
                "window_days": cfg.competition_views_window_days,
                "total_period_views": r(total_period_views),
                "channels": [
                    {
                        "channel_id": row["channel_id"],
                        "period_views": row["period_views"],
                        "view_share": row["view_share"],
                        "period_view_videos": row["period_view_videos"],
                        "lifetime_known_views": row["lifetime_known_views"],
                    }
                    for row in channel_rows
                ],
            },
            "publication_distribution": [
                {
                    "channel_id": row["channel_id"],
                    "videos": row["videos"],
                    "publication_share": row["publication_share"],
                }
                for row in sorted(
                    channel_rows,
                    key=lambda row: (-int(row.get("videos") or 0), str(row.get("channel_id"))),
                )
            ],
            "channels": channel_rows,
            "small_channels_count": small_channels_count,
            "verified_new_channels_count": verified_new_count,
            "recently_observed_channels_count": recently_observed_count,
            "new_participants_dynamics": {
                "current_window_channels": current_channels,
                "previous_window_channels": previous_channels,
                "new_channels_current_window": new_channels_current,
                "new_channels_previous_window": new_channels_previous,
                "new_channel_ratio_current": r(new_channel_ratio),
                "channel_growth_ratio": r(
                    as_float(primary_window.get("channel_growth_ratio"))
                    if isinstance(primary_window, dict)
                    else None
                ),
                "publication_rate_per_day": r(as_float(publication_rate_per_day)),
                "publication_rate_change_ratio": r(
                    as_float(publication_rate_change_ratio)
                ),
            },
            "competition_pressure_subscores": {
                name: r(value) for name, value in pressure_subscores.items()
            },
            "competition_pressure_weights_declared": {
                name: r(value, 6) for name, value in declared_weights.items()
            },
            "competition_pressure_weights_used": {
                name: r(value, 6) for name, value in used_weights.items()
            },
            "competition_pressure": r(pressure),
            "as_of": as_of.isoformat(),
            "channel_snapshots_used": sorted(
                {
                    snapshot_id
                    for observation in channels.values()
                    for snapshot_id in observation.snapshot_ids
                }
            ),
            "limitations": limitations,
        }

        if pressure is None:
            return ComponentResult(
                name="competition_level",
                score=None,
                basis="no_competition_signals",
                details=details,
                missing_reason="no_competition_signals",
            )
        favorability = round(clamp(100.0 - pressure, 0.0, 100.0), 4)
        details["competition_level_score"] = favorability
        return ComponentResult(
            name="competition_level",
            score=favorability,
            basis="100_minus_weighted_competition_pressure_period_views",
            details=details,
        )
