from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from discovery.trends.text import TitleFeatures


@dataclass(frozen=True, slots=True)
class TrendVideo:
    """Historical video view used by grouping and trend scoring (as of cutoff)."""

    video_id: str
    title: str | None
    channel_id: str
    published_at: datetime
    format: str
    default_language: str | None
    default_audio_language: str | None
    language: str | None
    category_id: str | None
    duration_seconds: int | None
    tags: frozenset[str]
    title_features: TitleFeatures
    metadata_snapshot_id: int
    video_snapshot_ids: tuple[int, ...]
    latest_views: int | None
    age_days: float | None
    views_per_day: float | None
    velocity_per_hour: float | None
    acceleration_per_hour2: float | None
    acceleration_direction: str
    rapid_growth: bool | None
    accelerating: bool | None
    outlier: bool | None
    outlier_score: float | None
    data_confidence: float


@dataclass(frozen=True, slots=True)
class PairEvidence:
    accepted: bool
    score: float
    shared_unigrams: tuple[str, ...]
    shared_phrases: tuple[str, ...]
    shared_tags: tuple[str, ...]
    title_signal_units: float
    semantic_signal: str | None
    category_match: bool
    format_match: bool
    language_match: bool
    duration_match: bool


@dataclass(frozen=True, slots=True)
class MemberEvidence:
    matched_keywords: tuple[str, ...]
    matched_tags: tuple[str, ...]
    matched_signals: tuple[str, ...]
    similarity_score: float


@dataclass(frozen=True, slots=True)
class TrendGroupCandidate:
    members: tuple[TrendVideo, ...]
    evidence: dict[str, MemberEvidence]
    trend_key: str
    label: str
    signature_terms: tuple[str, ...]
