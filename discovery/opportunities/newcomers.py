from __future__ import annotations

from datetime import datetime, timedelta

from discovery.opportunities.config import NEWCOMER_CATEGORIES, OpportunityConfig
from discovery.opportunities.types import (
    ChannelClassification,
    ChannelObservation,
    OpportunityVideo,
)
from discovery.opportunities.utils import (
    clamp,
    iso,
    median_optional,
    r,
)
from discovery.timeutils import to_utc


def _is_not_future(value: datetime | None, as_of: datetime) -> bool:
    return value is not None and to_utc(value) <= as_of


def classify_channel(
    channel: ChannelObservation,
    *,
    as_of: datetime,
    config: OpportunityConfig,
) -> ChannelClassification:
    """Classify one channel into exactly one mutually exclusive category.

    Priority (strongest evidence first):
    ``verified_new`` -> ``small_channel`` -> ``recently_observed`` -> ``unknown``.

    - ``verified_new`` requires a known channel creation date within the
      configured threshold. It is never inferred from first observation or
      from video publication dates.
    - ``small_channel`` requires a known channel subscriber snapshot at or
      before ``as_of`` within the configured threshold.
    - ``recently_observed`` requires the channel to have first appeared in our
      database within the configured threshold. It is explicitly NOT treated
      as a verified new channel.
    - ``unknown`` means there is not enough data to classify the channel.
    """

    as_of_utc = to_utc(as_of)
    reasons: list[str] = []

    metadata_visible = channel.row_created_at is None or _is_not_future(
        channel.row_created_at, as_of_utc
    )
    creation_known = (
        metadata_visible
        and channel.published_at is not None
        and _is_not_future(channel.published_at, as_of_utc)
    )
    age_days: float | None = None
    if creation_known:
        age_days = (as_of_utc - to_utc(channel.published_at)).total_seconds() / 86400.0

    subscriber_known = channel.subscriber_count is not None and (
        channel.latest_snapshot_at is None
        or _is_not_future(channel.latest_snapshot_at, as_of_utc)
    )
    subscriber_count = int(channel.subscriber_count) if subscriber_known else None

    first_observed = (
        to_utc(channel.first_observed_at)
        if _is_not_future(channel.first_observed_at, as_of_utc)
        else None
    )
    observed_age_days: float | None = None
    if first_observed is not None:
        observed_age_days = (as_of_utc - first_observed).total_seconds() / 86400.0

    if age_days is not None and age_days <= config.verified_new_max_age_days:
        category = "verified_new"
        reasons.append("channel_creation_date_within_threshold")
        if subscriber_count is not None and subscriber_count <= config.small_channel_max_subscribers:
            reasons.append("also_below_subscriber_threshold")
    elif subscriber_count is not None and subscriber_count <= config.small_channel_max_subscribers:
        category = "small_channel"
        reasons.append("subscriber_count_at_or_below_threshold")
        if age_days is None:
            reasons.append("channel_creation_date_missing")
        elif age_days > config.verified_new_max_age_days:
            reasons.append("channel_creation_date_older_than_threshold")
    elif (
        observed_age_days is not None
        and observed_age_days <= config.recently_observed_max_days
    ):
        category = "recently_observed"
        reasons.append("first_observed_within_threshold")
        reasons.append("not_verified_new")
        if age_days is None:
            reasons.append("channel_creation_date_missing")
        elif age_days > config.verified_new_max_age_days:
            reasons.append("channel_creation_date_older_than_threshold")
        if subscriber_count is None:
            reasons.append("subscriber_count_missing")
        else:
            reasons.append("subscriber_count_above_threshold")
    else:
        category = "unknown"
        if not creation_known:
            reasons.append("channel_creation_date_missing")
        else:
            reasons.append("channel_creation_date_older_than_threshold")
        if subscriber_count is None:
            reasons.append("subscriber_count_missing")
        else:
            reasons.append("subscriber_count_above_threshold")
        if first_observed is None:
            reasons.append("first_observed_missing")
        else:
            reasons.append("first_observed_older_than_threshold")

    return ChannelClassification(
        channel_id=channel.channel_id,
        category=category,
        reasons=tuple(dict.fromkeys(reasons)),
        channel_creation_date_known=creation_known,
        channel_age_days=age_days,
        subscriber_count=subscriber_count,
        first_observed_at=first_observed,
        observed_age_days=observed_age_days,
        subscriber_threshold=config.small_channel_max_subscribers,
    )


def _window_views_medians(
    videos: list[OpportunityVideo],
    *,
    as_of: datetime,
    window_hours: float,
) -> tuple[float | None, float | None]:
    current_start = as_of - timedelta(hours=window_hours)
    previous_start = current_start - timedelta(hours=window_hours)
    current = [
        float(video.views_per_day)
        for video in videos
        if video.views_per_day is not None
        and current_start < to_utc(video.published_at) <= as_of
    ]
    previous = [
        float(video.views_per_day)
        for video in videos
        if video.views_per_day is not None
        and previous_start < to_utc(video.published_at) <= current_start
    ]
    return median_optional(current), median_optional(previous)


def _category_stats(
    videos: list[OpportunityVideo],
    channel_ids: set[str],
    *,
    as_of: datetime,
    config: OpportunityConfig,
    window_hours: float,
) -> dict[str, object]:
    videos = [video for video in videos if video.channel_id in channel_ids]
    known_views = [
        int(video.latest_views) for video in videos if video.latest_views is not None
    ]
    known_views_per_day = [
        float(video.views_per_day) for video in videos if video.views_per_day is not None
    ]
    evaluable = [video for video in videos if video.outlier is not None]
    outlier_videos = [video for video in evaluable if video.outlier is True]
    rapid = sum(1 for video in videos if video.rapid_growth is True)
    accelerating = sum(1 for video in videos if video.accelerating is True)

    channels_evaluable = {
        video.channel_id for video in evaluable if video.channel_id is not None
    }
    channel_outlier_counts: dict[str, int] = {}
    for video in outlier_videos:
        if video.channel_id is not None:
            channel_outlier_counts[video.channel_id] = (
                channel_outlier_counts.get(video.channel_id, 0) + 1
            )
    successful_channels = {
        channel_id
        for channel_id, count in channel_outlier_counts.items()
        if count >= 1
    }
    repeat_success_channels = {
        channel_id
        for channel_id, count in channel_outlier_counts.items()
        if count >= config.repeat_success_min_videos
    }
    current_median, previous_median = _window_views_medians(
        videos, as_of=as_of, window_hours=window_hours
    )
    dynamics_ratio: float | None = None
    dynamics_score: float | None = None
    if current_median is not None and previous_median is not None and previous_median > 0:
        dynamics_ratio = (current_median - previous_median) / previous_median
        dynamics_score = 50.0 + 50.0 * clamp(dynamics_ratio, -1.0, 1.0)

    outlier_rate = len(outlier_videos) / len(evaluable) if evaluable else None
    successful_channel_share = (
        len(successful_channels) / len(channels_evaluable)
        if channels_evaluable
        else None
    )
    repeat_success_share = (
        len(repeat_success_channels) / len(channels_evaluable)
        if channels_evaluable
        else None
    )
    return {
        "channels": len(channel_ids),
        "videos": len(videos),
        "channels_with_videos": len({v.channel_id for v in videos if v.channel_id}),
        "known_views_videos": len(known_views),
        "median_views": r(median_optional([float(v) for v in known_views])),
        "median_views_per_day": r(median_optional(known_views_per_day)),
        "outlier_videos": len(outlier_videos),
        "outlier_evaluable_videos": len(evaluable),
        "outlier_rate": r(outlier_rate),
        "rapid_growth_videos": rapid,
        "accelerating_videos": accelerating,
        "successful_videos": len(outlier_videos),
        "success_rate": r(outlier_rate),
        "successful_videos_definition": "outlier == True relative to own channel/format baseline",
        "channels_with_evaluable_videos": len(channels_evaluable),
        "successful_channels": len(successful_channels),
        "successful_channel_share": r(successful_channel_share),
        "repeat_success_channels": len(repeat_success_channels),
        "repeat_success_share": r(repeat_success_share),
        "repeat_success_min_outlier_videos": config.repeat_success_min_videos,
        "median_views_per_day_current_window": r(current_median),
        "median_views_per_day_previous_window": r(previous_median),
        "views_dynamics_ratio": r(dynamics_ratio),
        "views_dynamics_score": r(dynamics_score),
    }


class NewcomerAnalyzer:
    """Separates verified new, small, recently observed and unknown channels."""

    def __init__(self, config: OpportunityConfig | None = None) -> None:
        self.config = config or OpportunityConfig()

    def classify(
        self, channel: ChannelObservation, *, as_of: datetime
    ) -> ChannelClassification:
        return classify_channel(channel, as_of=as_of, config=self.config)

    def analyze(
        self,
        videos: list[OpportunityVideo],
        channels: dict[str, ChannelObservation],
        *,
        as_of: datetime,
        window_hours: float = 168.0,
    ) -> dict[str, object]:
        as_of_utc = to_utc(as_of)
        classifications: dict[str, ChannelClassification] = {}
        video_channel_ids = {
            video.channel_id for video in videos if video.channel_id is not None
        }
        for channel_id in sorted(video_channel_ids):
            observation = channels.get(channel_id) or ChannelObservation(channel_id=channel_id)
            classifications[channel_id] = self.classify(observation, as_of=as_of_utc)

        videos_by_channel: dict[str, list[OpportunityVideo]] = {}
        for video in videos:
            if video.channel_id is not None:
                videos_by_channel.setdefault(video.channel_id, []).append(video)

        categories: dict[str, object] = {}
        for category in NEWCOMER_CATEGORIES:
            category_channel_ids = {
                channel_id
                for channel_id, classification in classifications.items()
                if classification.category == category
            }
            category_videos = [
                video
                for video in videos
                if video.channel_id in category_channel_ids
            ]
            categories[category] = _category_stats(
                category_videos,
                category_channel_ids,
                as_of=as_of_utc,
                config=self.config,
                window_hours=window_hours,
            )

        classification_details: dict[str, object] = {}
        for channel_id, classification in sorted(classifications.items()):
            observation = channels.get(channel_id) or ChannelObservation(channel_id=channel_id)
            classification_details[channel_id] = {
                "category": classification.category,
                "reasons": list(classification.reasons),
                "channel_creation_date_known": classification.channel_creation_date_known,
                "channel_age_days": r(classification.channel_age_days, 2),
                "subscriber_count": classification.subscriber_count,
                "small_channel_threshold": classification.subscriber_threshold,
                "first_observed_at": iso(classification.first_observed_at),
                "observed_age_days": r(classification.observed_age_days, 2),
                "channel_snapshot_at": iso(observation.latest_snapshot_at),
                "channel_snapshot_id": observation.latest_snapshot_id,
                "channel_metadata_snapshot_id": observation.metadata_snapshot_id,
                "channel_metadata_snapshot_at": iso(observation.metadata_snapshot_at),
                "subscriber_growth_abs": observation.subscriber_growth_abs,
                "subscriber_growth_ratio": r(observation.subscriber_growth_ratio),
                "total_views": observation.total_views,
                "total_views_growth_abs": observation.total_views_growth_abs,
                "total_views_growth_ratio": r(observation.total_views_growth_ratio),
                "videos_in_trend": len(videos_by_channel.get(channel_id, [])),
            }

        limitations: list[str] = []
        if not channels:
            limitations.append("channel_metadata_snapshots_unavailable")
        else:
            if not any(
                (channels.get(cid) or ChannelObservation(channel_id=cid)).latest_snapshot_id
                is not None
                for cid in video_channel_ids
            ):
                limitations.append("channel_snapshots_missing_at_as_of")
            if not any(
                c.channel_creation_date_known for c in classifications.values()
            ):
                limitations.append("channel_creation_dates_unavailable")
        limitations.append(
            "recently_observed_means_first_seen_in_database_not_channel_creation"
        )

        return {
            "categories": categories,
            "classifications": classification_details,
            "category_counts": {
                category: sum(
                    1
                    for classification in classifications.values()
                    if classification.category == category
                )
                for category in NEWCOMER_CATEGORIES
            },
            "eligible_newcomer_channels": sum(
                category["channels"]
                for category in (categories["verified_new"], categories["small_channel"])
            ),
            "channel_snapshot_ids": sorted(
                {
                    snapshot_id
                    for observation in channels.values()
                    for snapshot_id in observation.snapshot_ids
                }
            ),
            "limitations": limitations,
        }
