from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

SEARCH_ORDERS = ("date", "rating", "relevance", "title", "videoCount", "viewCount")
_ORDER_ALIASES = {
    "date": "date",
    "rating": "rating",
    "relevance": "relevance",
    "title": "title",
    "videocount": "videoCount",
    "video_count": "videoCount",
    "viewcount": "viewCount",
    "view_count": "viewCount",
}
CONTENT_TYPES = ("any", "short_candidate", "long_form")
VIDEO_FORMATS = ("short_candidate", "long_form", "unknown")

_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})?$")
_REGION_RE = re.compile(r"^[A-Z]{2}$")
_CATEGORY_RE = re.compile(r"^\d{1,16}$")


def _validate_count(value: int | None, field_name: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an int or None")
    if value < 0:
        raise ValueError(f"{field_name} must not be negative")


def _optional_text(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string or None")
    text = value.strip()
    return text or None


@dataclass(frozen=True, slots=True)
class ChannelStats:
    """Raw channel measurements; None means the API did not provide the value."""

    subscriber_count: int | None = None
    total_views: int | None = None
    video_count: int | None = None

    def __post_init__(self) -> None:
        _validate_count(self.subscriber_count, "subscriber_count")
        _validate_count(self.total_views, "total_views")
        _validate_count(self.video_count, "video_count")

    @property
    def has_measurements(self) -> bool:
        return any(
            value is not None
            for value in (self.subscriber_count, self.total_views, self.video_count)
        )


@dataclass(frozen=True, slots=True)
class VideoStats:
    """Raw video measurements; None means the API did not provide the value."""

    view_count: int | None = None
    like_count: int | None = None
    comment_count: int | None = None

    def __post_init__(self) -> None:
        _validate_count(self.view_count, "view_count")
        _validate_count(self.like_count, "like_count")
        _validate_count(self.comment_count, "comment_count")

    @property
    def has_measurements(self) -> bool:
        return any(
            value is not None
            for value in (self.view_count, self.like_count, self.comment_count)
        )


@dataclass(frozen=True, slots=True)
class ChannelData:
    channel_id: str
    title: str | None = None
    published_at: datetime | None = None
    country: str | None = None
    stats: ChannelStats | None = None
    thumbnail_urls: dict[str, dict[str, object]] | None = None
    banner_url: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.channel_id, str) or not self.channel_id.strip():
            raise ValueError("channel_id must be a non-empty string")


@dataclass(frozen=True, slots=True)
class VideoData:
    video_id: str
    channel_id: str | None = None
    channel_title: str | None = None
    title: str | None = None
    description: str | None = None
    published_at: datetime | None = None
    duration: str | None = None
    video_url: str | None = None
    stats: VideoStats | None = None
    duration_seconds: int | None = None
    default_language: str | None = None
    default_audio_language: str | None = None
    category_id: str | None = None
    live_broadcast_content: str | None = None
    definition: str | None = None
    has_captions: bool | None = None
    licensed_content: bool | None = None
    embeddable: bool | None = None
    tags: tuple[str, ...] | None = None
    topic_categories: tuple[str, ...] | None = None
    # Stage 8.1: raw YouTube snippet.thumbnails metadata (variant -> {url,width,height}).
    # This is metadata only; image bytes are fetched separately by ThumbnailStore.
    thumbnail_urls: dict[str, dict[str, object]] | None = None
    format: str = "unknown"
    format_is_estimate: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.video_id, str) or not self.video_id.strip():
            raise ValueError("video_id must be a non-empty string")
        if self.duration_seconds is not None:
            if isinstance(self.duration_seconds, bool) or not isinstance(self.duration_seconds, int):
                raise TypeError("duration_seconds must be an int or None")
            if self.duration_seconds < 0:
                raise ValueError("duration_seconds must not be negative")
        if self.format not in VIDEO_FORMATS:
            raise ValueError(f"Unsupported video format: {self.format!r}")


@dataclass(frozen=True, slots=True)
class SearchQuerySpec:
    """A persisted search profile used by the collector."""

    id: int
    phrase: str
    language: str | None = None
    region: str | None = None
    published_within_days: int | None = None
    order: str = "date"
    category_id: str | None = None
    content_type: str = "any"
    active: bool = True


def normalize_search_query(
    *,
    phrase: object,
    language: object = None,
    region: object = None,
    published_within_days: object = None,
    order: object = "date",
    category_id: object = None,
    content_type: object = "any",
    active: object = True,
) -> dict[str, object]:
    """Validate and normalize search-profile fields for persistence."""

    if not isinstance(phrase, str) or not phrase.strip():
        raise ValueError("query phrase must be a non-empty string")
    clean_phrase = " ".join(phrase.strip().split())
    if len(clean_phrase) > 500:
        raise ValueError("query phrase must not exceed 500 characters")

    clean_language = _optional_text(language, field_name="language")
    if clean_language is not None:
        clean_language = clean_language.lower()
        if not _LANGUAGE_RE.fullmatch(clean_language):
            raise ValueError(
                "language must be an ISO 639-1 code such as 'en' or a locale like 'pt-br'"
            )

    clean_region = _optional_text(region, field_name="region")
    if clean_region is not None:
        clean_region = clean_region.upper()
        if not _REGION_RE.fullmatch(clean_region):
            raise ValueError("region must be a two-letter ISO 3166-1 code such as 'US'")

    if published_within_days is None or published_within_days == "":
        clean_days: int | None = None
    else:
        if isinstance(published_within_days, bool):
            raise ValueError("published_within_days must be an integer or None")
        try:
            clean_days = int(published_within_days)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("published_within_days must be an integer or None") from exc
        if not 1 <= clean_days <= 3650:
            raise ValueError("published_within_days must be between 1 and 3650")

    if not isinstance(order, str):
        raise ValueError("order must be a string")
    clean_order = _ORDER_ALIASES.get(order.strip().lower())
    if clean_order is None:
        raise ValueError(
            "order must be one of: " + ", ".join(SEARCH_ORDERS)
        )

    clean_category = _optional_text(category_id, field_name="category_id")
    if clean_category is not None and not _CATEGORY_RE.fullmatch(clean_category):
        raise ValueError("category_id must contain only digits")

    if not isinstance(content_type, str):
        raise ValueError("content_type must be a string")
    clean_content_type = content_type.strip().lower()
    if clean_content_type not in CONTENT_TYPES:
        raise ValueError("content_type must be one of: " + ", ".join(CONTENT_TYPES))

    if not isinstance(active, bool):
        raise ValueError("active must be a boolean")

    return {
        "phrase": clean_phrase,
        "language": clean_language,
        "region": clean_region,
        "published_within_days": clean_days,
        "order": clean_order,
        "category_id": clean_category,
        "content_type": clean_content_type,
        "active": active,
    }


@dataclass(slots=True)
class RunProgress:
    """Collector progress counters persisted on collection_runs."""

    search_queries_processed: int = 0
    search_pages_fetched: int = 0
    videos_found: int = 0
    videos_new: int = 0
    videos_updated: int = 0
    channels_processed: int = 0
    items_skipped: int = 0


@dataclass(frozen=True, slots=True)
class ApiUsage:
    search_list_calls: int = 0
    videos_list_calls: int = 0
    channels_list_calls: int = 0

    @property
    def general_calls(self) -> int:
        return self.videos_list_calls + self.channels_list_calls


@dataclass(frozen=True, slots=True)
class SearchHit:
    video_id: str
    position: int | None = None
    page_number: int | None = None
