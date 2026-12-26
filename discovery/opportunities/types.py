from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class OpportunityVideo:
    """Historical trend member used by the Opportunity Engine (at as_of)."""

    video_id: str
    channel_id: str | None
    published_at: datetime
    format: str = "unknown"
    duration_seconds: int | None = None
    title: str | None = None
    default_language: str | None = None
    default_audio_language: str | None = None
    category_id: str | None = None
    metadata_snapshot_id: int | None = None
    latest_views: int | None = None
    views_per_day: float | None = None
    velocity_per_hour: float | None = None
    acceleration_direction: str = "unknown"
    rapid_growth: bool | None = None
    accelerating: bool | None = None
    outlier: bool | None = None
    outlier_score: float | None = None
    data_confidence: float | None = None
    video_snapshot_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ChannelObservation:
    """Channel data resolved strictly as of a cutoff.

    ``published_at`` is the channel creation date from the channel metadata row
    (``channels.published_at``). Audit fields are kept separately so that the
    analyzer can refuse to use metadata that was not present in the database at
    ``as_of``.
    """

    channel_id: str
    published_at: datetime | None = None
    row_created_at: datetime | None = None
    first_observed_at: datetime | None = None
    subscriber_count: int | None = None
    total_views: int | None = None
    video_count: int | None = None
    latest_snapshot_id: int | None = None
    latest_snapshot_at: datetime | None = None
    earliest_snapshot_id: int | None = None
    earliest_snapshot_at: datetime | None = None
    earliest_subscriber_count: int | None = None
    earliest_total_views: int | None = None
    snapshot_ids: tuple[int, ...] = ()
    metadata_snapshot_id: int | None = None
    metadata_snapshot_at: datetime | None = None

    @property
    def subscriber_growth_abs(self) -> int | None:
        if self.subscriber_count is None or self.earliest_subscriber_count is None:
            return None
        return int(self.subscriber_count) - int(self.earliest_subscriber_count)

    @property
    def subscriber_growth_ratio(self) -> float | None:
        growth = self.subscriber_growth_abs
        if growth is None or not self.earliest_subscriber_count:
            return None
        return growth / float(self.earliest_subscriber_count)

    @property
    def total_views_growth_abs(self) -> int | None:
        if self.total_views is None or self.earliest_total_views is None:
            return None
        return int(self.total_views) - int(self.earliest_total_views)

    @property
    def total_views_growth_ratio(self) -> float | None:
        growth = self.total_views_growth_abs
        if growth is None or not self.earliest_total_views:
            return None
        return growth / float(self.earliest_total_views)


@dataclass(frozen=True, slots=True)
class VideoSnapshotObservation:
    snapshot_id: int
    captured_at: datetime
    view_count: int | None


@dataclass(frozen=True, slots=True)
class ChannelClassification:
    channel_id: str
    category: str
    reasons: tuple[str, ...]
    channel_creation_date_known: bool
    channel_age_days: float | None
    subscriber_count: int | None
    first_observed_at: datetime | None
    observed_age_days: float | None
    subscriber_threshold: int


@dataclass(slots=True)
class ComponentResult:
    """Normalized component result with persisted raw details."""

    name: str
    score: float | None
    basis: str
    details: dict[str, object] = field(default_factory=dict)
    missing_reason: str | None = None
