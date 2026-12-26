from __future__ import annotations

from datetime import datetime

from discovery.analytics.scoring import preliminary_score
from discovery.database.repository import Repository
from discovery.timeutils import parse_utc, to_utc, utc_now


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")


def build_report(
    repository: Repository,
    limit: int = 20,
    *,
    now: datetime | None = None,
    as_of: datetime | None = None,
) -> list[dict[str, object]]:
    """Build a sorted preliminary report using only known measurements.

    Subscriber counts come from the latest channel snapshot, never from a copy
    on the video. Video statistics come from the latest video snapshot. When
    ``now`` or ``as_of`` is supplied, only snapshots captured at or before that
    moment are used, preventing future-data leakage in historical reports.
    """

    _validate_limit(limit)
    reference = as_of if as_of is not None else now
    current_time = to_utc(reference) if reference is not None else utc_now()
    result: list[dict[str, object]] = []

    for row in repository.list_video_report_rows(as_of=current_time):
        published_at = parse_utc(row.get("published_at"))
        age_days: float | None = None
        if published_at is not None:
            age_days = (current_time - published_at).total_seconds() / 86400.0

        views = row.get("view_count")
        subscribers = row.get("subscriber_count")
        score = preliminary_score(
            view_count=views if isinstance(views, int) else None,
            subscriber_count=subscribers if isinstance(subscribers, int) else None,
            age_days=age_days,
        )
        channel_title = row.get("channel_title") or row.get("video_channel_title")

        result.append(
            {
                "video_id": row.get("video_id"),
                "title": row.get("title"),
                "channel_title": channel_title,
                "views": views,
                "likes": row.get("like_count"),
                "comments": row.get("comment_count"),
                "subs": subscribers,
                "age_days": age_days,
                "url": row.get("video_url"),
                "format": row.get("format") or "unknown",
                "format_is_estimate": bool(row.get("format_is_estimate", True)),
                "default_language": row.get("default_language"),
                "default_audio_language": row.get("default_audio_language"),
                "category_id": row.get("category_id"),
                "duration": row.get("duration"),
                "duration_seconds": row.get("duration_seconds"),
                "score": score.score,
                "confidence": score.confidence,
                "ratio_component": score.ratio_component,
                "velocity_component": score.velocity_component,
                "views_per_day": score.views_per_day,
                "notes": score.notes,
                "snapshot_at": row.get("snapshot_at"),
                "channel_snapshot_at": row.get("channel_snapshot_at"),
            }
        )

    def sort_key(item: dict[str, object]) -> tuple[object, ...]:
        score = item["score"]
        views = item["views"]
        return (
            score is not None,
            score if isinstance(score, (int, float)) else float("-inf"),
            item["confidence"],
            views is not None,
            views if isinstance(views, int) else -1,
            str(item["video_id"] or ""),
        )

    result.sort(key=sort_key, reverse=True)
    return result[:limit]
