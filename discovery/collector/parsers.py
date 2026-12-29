from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from discovery.collector.duration import classify_format, parse_duration_seconds
from discovery.database.records import ChannelData, ChannelStats, VideoData, VideoStats
from discovery.timeutils import parse_utc


def _optional_text(value: Any) -> str | None:
    if value is None or not isinstance(value, str):
        return None
    return value


def _optional_stripped_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _optional_count(value: Any) -> int | None:
    """Parse a YouTube statistic without ever turning missing data into zero."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value.is_integer() and value >= 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def _optional_real_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _optional_string_tuple(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    return tuple(item for item in value if isinstance(item, str))


def _optional_thumbnails(value: Any) -> dict[str, dict[str, object]] | None:
    """Parse snippet.thumbnails metadata without downloading image content."""

    if not isinstance(value, Mapping):
        return None
    parsed: dict[str, dict[str, object]] = {}
    for raw_variant, raw_entry in value.items():
        if not isinstance(raw_variant, str) or not isinstance(raw_entry, Mapping):
            continue
        variant = raw_variant.strip().lower()
        if not variant or len(variant) > 32 or not variant.replace("_", "").isalnum():
            continue
        raw_url = raw_entry.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            continue
        url = raw_url.strip()
        if len(url) > 4096:
            continue
        width = raw_entry.get("width")
        height = raw_entry.get("height")
        parsed[variant] = {
            "url": url,
            "width": width if isinstance(width, int) and not isinstance(width, bool) and width > 0 else None,
            "height": height if isinstance(height, int) and not isinstance(height, bool) and height > 0 else None,
        }
    return parsed or None


def parse_channel(item: Mapping[str, Any] | None) -> ChannelData | None:
    if not isinstance(item, Mapping):
        return None
    channel_id = item.get("id")
    if not isinstance(channel_id, str) or not channel_id.strip():
        return None

    snippet = item.get("snippet")
    if not isinstance(snippet, Mapping):
        snippet = {}

    raw_statistics = item.get("statistics")
    stats: ChannelStats | None = None
    if isinstance(raw_statistics, Mapping):
        subscriber_count = _optional_count(raw_statistics.get("subscriberCount"))
        if raw_statistics.get("hiddenSubscriberCount") is True:
            subscriber_count = None
        stats = ChannelStats(
            subscriber_count=subscriber_count,
            total_views=_optional_count(raw_statistics.get("viewCount")),
            video_count=_optional_count(raw_statistics.get("videoCount")),
        )

    country = _optional_text(snippet.get("country"))
    if country is not None:
        country = country.strip().upper() or None
    branding = item.get("brandingSettings")
    if not isinstance(branding, Mapping):
        branding = {}
    branding_image = branding.get("image")
    if not isinstance(branding_image, Mapping):
        branding_image = {}
    banner_url = _optional_stripped_text(
        branding_image.get("bannerExternalUrl")
    ) or _optional_stripped_text(branding_image.get("bannerUrl"))
    if banner_url is not None and len(banner_url) > 4096:
        banner_url = None

    return ChannelData(
        channel_id=channel_id.strip(),
        title=_optional_text(snippet.get("title")),
        published_at=parse_utc(snippet.get("publishedAt")),
        country=country,
        stats=stats,
        thumbnail_urls=_optional_thumbnails(snippet.get("thumbnails")),
        banner_url=banner_url,
    )


def parse_video(
    item: Mapping[str, Any] | None, *, short_max_seconds: int = 180
) -> VideoData | None:
    if not isinstance(item, Mapping):
        return None
    video_id = item.get("id")
    if not isinstance(video_id, str) or not video_id.strip():
        return None
    video_id = video_id.strip()

    snippet = item.get("snippet")
    if not isinstance(snippet, Mapping):
        snippet = {}
    content_details = item.get("contentDetails")
    if not isinstance(content_details, Mapping):
        content_details = {}
    topic_details = item.get("topicDetails")
    if not isinstance(topic_details, Mapping):
        topic_details = {}

    raw_statistics = item.get("statistics")
    stats: VideoStats | None = None
    if isinstance(raw_statistics, Mapping):
        stats = VideoStats(
            view_count=_optional_count(raw_statistics.get("viewCount")),
            like_count=_optional_count(raw_statistics.get("likeCount")),
            comment_count=_optional_count(raw_statistics.get("commentCount")),
        )

    channel_id = _optional_text(snippet.get("channelId"))
    if channel_id is not None:
        channel_id = channel_id.strip() or None

    duration_iso = _optional_text(content_details.get("duration"))
    duration_seconds = parse_duration_seconds(duration_iso)
    video_format, format_is_estimate = classify_format(
        duration_seconds, short_max_seconds
    )

    return VideoData(
        video_id=video_id,
        channel_id=channel_id,
        channel_title=_optional_text(snippet.get("channelTitle")),
        title=_optional_text(snippet.get("title")),
        description=_optional_text(snippet.get("description")),
        published_at=parse_utc(snippet.get("publishedAt")),
        duration=duration_iso,
        duration_seconds=duration_seconds,
        video_url=f"https://www.youtube.com/watch?v={video_id}",
        stats=stats,
        default_language=_optional_stripped_text(snippet.get("defaultLanguage")),
        default_audio_language=_optional_stripped_text(
            snippet.get("defaultAudioLanguage")
        ),
        category_id=_optional_stripped_text(snippet.get("categoryId")),
        live_broadcast_content=_optional_stripped_text(
            snippet.get("liveBroadcastContent")
        ),
        definition=_optional_stripped_text(content_details.get("definition")),
        has_captions=_optional_bool(content_details.get("caption")),
        licensed_content=_optional_real_bool(content_details.get("licensedContent")),
        embeddable=_optional_real_bool(content_details.get("embeddable")),
        tags=_optional_string_tuple(snippet.get("tags")),
        topic_categories=_optional_string_tuple(topic_details.get("topicCategories")),
        thumbnail_urls=_optional_thumbnails(snippet.get("thumbnails")),
        format=video_format,
        format_is_estimate=format_is_estimate,
    )
