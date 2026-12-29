"""Stage 8.3 analytical dataset builder.

Builds a reproducible matched case-control dataset strictly as of a cutoff:

* ``fast_growing`` videos are videos whose view velocity is at or above the
  configured threshold;
* ``control`` videos are ordinary videos in the same matched strata;
* videos with insufficient history/data quality or no matched peer are
  excluded with explicit reasons.

Comparisons are controlled on video format, age bucket, channel-size bucket,
topic bucket and publication period bucket. Holdout splitting is grouped by
channel so a channel never appears in both discovery and holdout. All data
loads are bounded by ``<= as_of``; future snapshots/features/metadata are never
visible.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select

from discovery.database.models import (
    ChannelFeatureRecord,
    ChannelSnapshot,
    Video,
    VideoFeatureRecord,
    VideoMetadataSnapshot,
    VideoSnapshot,
)
from discovery.patterns.config import Stage8Config
from discovery.patterns.content import content_metadata_signals
from discovery.patterns.extractors import compute_text_stats
from discovery.patterns.visual import derive_channel_features
from discovery.timeutils import to_utc, utc_now

COMPARABLE_FORMATS = frozenset({"short_candidate", "long_form"})
GROUP_FAST = "fast_growing"
GROUP_CONTROL = "control"
SPLIT_DISCOVERY = "discovery"
SPLIT_HOLDOUT = "holdout"

FEATURE_DEFINITIONS: dict[str, dict[str, object]] = {
    "bright_thumbnail": {
        "kind": "boolean",
        "definition": "image_color_stats mean_luma >= 128",
        "threshold": 128.0,
    },
    "dark_thumbnail": {
        "kind": "boolean",
        "definition": "image_color_stats mean_luma <= 64",
        "threshold": 64.0,
    },
    "high_contrast_thumbnail": {
        "kind": "boolean",
        "definition": "image_color_stats std_luma >= 50",
        "threshold": 50.0,
    },
    "high_saturation_thumbnail": {
        "kind": "boolean",
        "definition": "image_color_stats mean_saturation >= 128",
        "threshold": 128.0,
    },
    "low_saturation_thumbnail": {
        "kind": "boolean",
        "definition": "image_color_stats mean_saturation <= 64",
        "threshold": 64.0,
    },
    "warm_thumbnail": {
        "kind": "boolean",
        "definition": "image_color_stats mean_r - mean_b >= 20",
        "threshold": 20.0,
    },
    "title_has_question": {
        "kind": "boolean",
        "definition": "historical title contains '?'",
    },
    "title_has_exclamation": {
        "kind": "boolean",
        "definition": "historical title contains '!'",
    },
    "title_has_digit": {
        "kind": "boolean",
        "definition": "historical title contains a digit",
    },
    "title_has_uppercase_word": {
        "kind": "boolean",
        "definition": "historical title contains an uppercase word of >=3 letters",
    },
    "title_long": {
        "kind": "boolean",
        "definition": "metadata_text_stats title_char_count >= 50",
        "threshold": 50.0,
    },
    "title_short": {
        "kind": "boolean",
        "definition": "metadata_text_stats title_char_count <= 25",
        "threshold": 25.0,
    },
    "description_nonempty": {
        "kind": "boolean",
        "definition": "historical description is known and non-empty",
    },
    "has_topic_categories": {
        "kind": "boolean",
        "definition": "historical topic_categories is known and non-empty",
    },
    "mean_luma": {"kind": "numeric", "definition": "image_color_stats mean_luma"},
    "std_luma": {"kind": "numeric", "definition": "image_color_stats std_luma"},
    "mean_saturation": {
        "kind": "numeric",
        "definition": "image_color_stats mean_saturation",
    },
    "std_saturation": {
        "kind": "numeric",
        "definition": "image_color_stats std_saturation",
    },
    "mean_r": {"kind": "numeric", "definition": "image_color_stats mean_rgb[0]"},
    "mean_g": {"kind": "numeric", "definition": "image_color_stats mean_rgb[1]"},
    "mean_b": {"kind": "numeric", "definition": "image_color_stats mean_rgb[2]"},
    "std_r": {"kind": "numeric", "definition": "image_color_stats std_rgb[0]"},
    "std_g": {"kind": "numeric", "definition": "image_color_stats std_rgb[1]"},
    "std_b": {"kind": "numeric", "definition": "image_color_stats std_rgb[2]"},
    "title_char_count": {
        "kind": "numeric",
        "definition": "metadata_text_stats title_char_count",
    },
    "title_word_count": {
        "kind": "numeric",
        "definition": "metadata_text_stats title_word_count",
    },
    "description_char_count": {
        "kind": "numeric",
        "definition": "metadata_text_stats description_char_count",
    },
    "description_word_count": {
        "kind": "numeric",
        "definition": "metadata_text_stats description_word_count",
    },
    "tags_count": {
        "kind": "numeric",
        "definition": "metadata_text_stats tags_count",
    },
    "topic_categories_count": {
        "kind": "numeric",
        "definition": "metadata_text_stats topic_categories_count",
    },
    "thumbnail_phash": {
        "kind": "categorical",
        "definition": "image_perceptual_hash result hash_hex (exact 64-bit dHash)",
    },
    # Richer local visual descriptors (derived from image_color_stats result).
    "thumbnail_centered_focus": {
        "kind": "boolean",
        "definition": "visual composition_focus == center",
    },
    "thumbnail_rule_of_thirds_focus": {
        "kind": "boolean",
        "definition": "visual composition_focus == rule_of_thirds",
    },
    "thumbnail_high_edge_density": {
        "kind": "boolean",
        "definition": "visual edge_density >= 0.22",
        "threshold": 0.22,
    },
    "thumbnail_high_colorfulness": {
        "kind": "boolean",
        "definition": "Hasler-Suesstrunk colorfulness >= 40",
        "threshold": 40.0,
    },
    "thumbnail_person_region": {
        "kind": "boolean",
        "definition": "broad skin-tone pixel share >= 0.05 (heuristic, not identity recognition)",
        "threshold": 0.05,
    },
    "thumbnail_person_centered": {
        "kind": "boolean",
        "definition": "skin_zone == center (heuristic)",
    },
    "thumbnail_warm_palette": {
        "kind": "boolean",
        "definition": "dominant hue family is warm (red/orange/yellow/magenta)",
    },
    "thumbnail_cool_palette": {
        "kind": "boolean",
        "definition": "dominant hue family is cool (green/cyan/blue/purple)",
    },
    "thumbnail_balanced_composition": {
        "kind": "boolean",
        "definition": "visual composition_focus == balanced",
    },
    "colorfulness": {"kind": "numeric", "definition": "visual colorfulness"},
    "edge_density": {"kind": "numeric", "definition": "visual edge_density"},
    "center_salience": {"kind": "numeric", "definition": "visual center_salience"},
    "skin_tone_share": {"kind": "numeric", "definition": "visual skin_tone_share (heuristic)"},
    "center_edge_density": {"kind": "numeric", "definition": "visual center_edge_density"},
    "left_edge_density": {"kind": "numeric", "definition": "visual left_edge_density"},
    "right_edge_density": {"kind": "numeric", "definition": "visual right_edge_density"},
    "visual_style_cluster": {
        "kind": "categorical",
        "definition": "combined palette/layout/edge visual style cluster (not image identity)",
    },
    "dominant_hue_family": {
        "kind": "categorical",
        "definition": "visual dominant_hue_family",
    },
    # Channel branding visual features.
    "channel_avatar_style_cluster": {
        "kind": "categorical",
        "definition": "channel avatar visual style cluster",
    },
    "channel_banner_style_cluster": {
        "kind": "categorical",
        "definition": "channel banner visual style cluster",
    },
    "channel_avatar_bright": {"kind": "boolean", "definition": "avatar luma_label == bright"},
    "channel_avatar_high_contrast": {"kind": "boolean", "definition": "avatar contrast_label == high"},
    "channel_avatar_high_saturation": {"kind": "boolean", "definition": "avatar saturation_label == high"},
    "channel_avatar_centered_focus": {"kind": "boolean", "definition": "avatar composition_focus == center"},
    "channel_avatar_warm_palette": {"kind": "boolean", "definition": "avatar warm hue family"},
    "channel_avatar_colorful": {"kind": "boolean", "definition": "avatar colorfulness >= 40"},
    "channel_avatar_person_region": {"kind": "boolean", "definition": "avatar skin-tone region heuristic >= 0.05"},
    "channel_banner_bright": {"kind": "boolean", "definition": "banner luma_label == bright"},
    "channel_banner_high_contrast": {"kind": "boolean", "definition": "banner contrast_label == high"},
    "channel_banner_high_saturation": {"kind": "boolean", "definition": "banner saturation_label == high"},
    "channel_banner_centered_focus": {"kind": "boolean", "definition": "banner composition_focus == center"},
    "channel_banner_warm_palette": {"kind": "boolean", "definition": "banner warm hue family"},
    "channel_banner_colorful": {"kind": "boolean", "definition": "banner colorfulness >= 40"},
    "channel_banner_person_region": {"kind": "boolean", "definition": "banner skin-tone region heuristic >= 0.05"},
    "channel_branding_hue_consistent": {
        "kind": "boolean",
        "definition": "avatar and banner share the same dominant hue family",
    },
    # Metadata/text content signals (available without transcript).
    "title_question_hook": {"kind": "boolean", "definition": "title contains '?' or starts with a question word"},
    "title_curiosity_gap": {"kind": "boolean", "definition": "title contains curiosity-gap lexical markers"},
    "title_conflict": {"kind": "boolean", "definition": "title contains contrast/conflict markers"},
    "title_emotional_trigger": {"kind": "boolean", "definition": "title contains emotional lexical markers"},
    "title_how_to": {"kind": "boolean", "definition": "title starts with how-to phrase"},
    "title_list_format": {"kind": "boolean", "definition": "title uses list/top numbering format"},
    "title_personal_address": {"kind": "boolean", "definition": "title addresses the viewer directly"},
    "title_superlative": {"kind": "boolean", "definition": "title contains superlative/absolute wording"},
    "description_has_timestamps": {"kind": "boolean", "definition": "description contains chapter timestamps"},
    "description_has_links": {"kind": "boolean", "definition": "description contains URLs"},
    "description_has_hashtags": {"kind": "boolean", "definition": "description contains hashtags"},
    "description_has_cta": {"kind": "boolean", "definition": "description contains call-to-action markers"},
    "description_curiosity_cues": {"kind": "boolean", "definition": "description contains curiosity lexical markers"},
    # Optional transcript signals (only produced when a transcript exists).
    "transcript_opens_with_question": {"kind": "boolean", "definition": "transcript opening contains a question"},
    "transcript_hook_curiosity": {"kind": "boolean", "definition": "transcript opening contains curiosity markers"},
    "transcript_hook_direct_address": {"kind": "boolean", "definition": "transcript opening addresses viewer",},
    "transcript_has_conflict_markers": {"kind": "boolean", "definition": "transcript contains conflict/contrast markers"},
    "transcript_has_emotional_markers": {"kind": "boolean", "definition": "transcript contains emotional lexical markers"},
    "transcript_has_resolution_near_end": {"kind": "boolean", "definition": "transcript tail contains resolution markers"},
    "transcript_uses_first_person": {"kind": "boolean", "definition": "transcript uses first-person markers"},
    "transcript_uses_direct_address": {"kind": "boolean", "definition": "transcript addresses viewer directly"},
    "transcript_has_cta": {"kind": "boolean", "definition": "transcript contains call-to-action markers"},
    "transcript_question_density": {"kind": "numeric", "definition": "transcript question marks per 1000 words"},
    "transcript_word_count": {"kind": "numeric", "definition": "transcript word count"},
    "transcript_hook_words": {"kind": "numeric", "definition": "words in transcript segments within first 30 seconds"},
    "transcript_hook_speech_rate_wpm": {"kind": "numeric", "definition": "opening 30s speech rate words per minute"},
}

BOOLEAN_FEATURES = tuple(
    name for name, meta in FEATURE_DEFINITIONS.items() if meta["kind"] == "boolean"
)
NUMERIC_FEATURES = tuple(
    name for name, meta in FEATURE_DEFINITIONS.items() if meta["kind"] == "numeric"
)
CATEGORICAL_CANDIDATE_FEATURES = (
    "thumbnail_phash",
    "visual_style_cluster",
    "dominant_hue_family",
    "channel_avatar_style_cluster",
    "channel_banner_style_cluster",
)


class PatternAnalysisConfig:
    """Tunable deterministic settings for dataset construction and discovery."""

    __slots__ = (
        "algorithm_version",
        "min_snapshots",
        "min_observation_span_hours",
        "growth_window_days",
        "success_min_views_per_day",
        "min_data_confidence",
        "min_group_videos",
        "min_group_channels",
        "min_support_channels",
        "min_prevalence_difference",
        "min_numeric_effect",
        "max_videos",
        "max_analysis_seconds",
        "bootstrap_iterations",
        "random_seed",
        "holdout_fraction",
        "alpha",
        "holdout_alpha",
        "early_min_channels",
        "early_min_prevalence_difference",
        "early_max_p_value",
        "max_phash_candidates",
        "max_candidates",
        "max_evidence_items",
        "max_counterexamples",
        "min_niche_count",
    )

    def __init__(
        self,
        *,
        algorithm_version: str = "stage83-pattern-v1",
        min_snapshots: int = 2,
        min_observation_span_hours: float = 1.0,
        growth_window_days: int = 30,
        success_min_views_per_day: float = 1000.0,
        min_data_confidence: float = 0.35,
        min_group_videos: int = 4,
        min_group_channels: int = 3,
        min_support_channels: int = 3,
        min_prevalence_difference: float = 0.20,
        min_numeric_effect: float = 0.60,
        max_videos: int = 1000,
        max_analysis_seconds: float = 30.0,
        bootstrap_iterations: int = 300,
        random_seed: int = 42,
        holdout_fraction: float = 0.30,
        alpha: float = 0.05,
        holdout_alpha: float = 0.15,
        early_min_channels: int = 2,
        early_min_prevalence_difference: float = 0.15,
        early_max_p_value: float = 0.10,
        max_phash_candidates: int = 20,
        max_candidates: int = 250,
        max_evidence_items: int = 5,
        max_counterexamples: int = 3,
        min_niche_count: int = 2,
    ) -> None:
        self.algorithm_version = str(algorithm_version)
        self.min_snapshots = int(min_snapshots)
        self.min_observation_span_hours = float(min_observation_span_hours)
        self.growth_window_days = int(growth_window_days)
        self.success_min_views_per_day = float(success_min_views_per_day)
        self.min_data_confidence = float(min_data_confidence)
        self.min_group_videos = int(min_group_videos)
        self.min_group_channels = int(min_group_channels)
        self.min_support_channels = int(min_support_channels)
        self.min_prevalence_difference = float(min_prevalence_difference)
        self.min_numeric_effect = float(min_numeric_effect)
        self.max_videos = int(max_videos)
        self.max_analysis_seconds = float(max_analysis_seconds)
        self.bootstrap_iterations = int(bootstrap_iterations)
        self.random_seed = int(random_seed)
        self.holdout_fraction = float(holdout_fraction)
        self.alpha = float(alpha)
        self.holdout_alpha = float(holdout_alpha)
        self.early_min_channels = int(early_min_channels)
        self.early_min_prevalence_difference = float(early_min_prevalence_difference)
        self.early_max_p_value = float(early_max_p_value)
        self.max_phash_candidates = int(max_phash_candidates)
        self.max_candidates = int(max_candidates)
        self.max_evidence_items = int(max_evidence_items)
        self.max_counterexamples = int(max_counterexamples)
        self.min_niche_count = int(min_niche_count)
        self._validate()

    def _validate(self) -> None:
        if self.min_snapshots < 2:
            raise ValueError("min_snapshots must be at least 2")
        if self.min_observation_span_hours <= 0:
            raise ValueError("min_observation_span_hours must be positive")
        if self.growth_window_days < 1:
            raise ValueError("growth_window_days must be positive")
        if self.success_min_views_per_day <= 0:
            raise ValueError("success_min_views_per_day must be positive")
        if not 0.0 <= self.min_data_confidence <= 1.0:
            raise ValueError("min_data_confidence must be between 0 and 1")
        for name in (
            "min_group_videos",
            "min_group_channels",
            "min_support_channels",
            "max_videos",
            "bootstrap_iterations",
            "early_min_channels",
            "max_phash_candidates",
            "max_candidates",
            "max_evidence_items",
            "max_counterexamples",
            "min_niche_count",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_analysis_seconds <= 0:
            raise ValueError("max_analysis_seconds must be positive")
        if not 0.0 <= self.holdout_fraction < 0.5:
            raise ValueError("holdout_fraction must be in [0, 0.5)")
        if not 0.0 < self.alpha < 1.0 or not 0.0 < self.holdout_alpha < 1.0:
            raise ValueError("alpha thresholds must be in (0, 1)")
        if not 0.0 <= self.min_prevalence_difference <= 1.0:
            raise ValueError("min_prevalence_difference must be in [0, 1]")
        if self.min_numeric_effect < 0:
            raise ValueError("min_numeric_effect must be non-negative")
        if self.early_max_p_value <= 0:
            raise ValueError("early_max_p_value must be positive")

    @classmethod
    def from_stage8_config(cls, config: Stage8Config, **overrides: object) -> "PatternAnalysisConfig":
        values: dict[str, object] = {
            "max_videos": config.pattern_max_videos,
            "max_analysis_seconds": config.pattern_max_analysis_seconds,
            "bootstrap_iterations": config.pattern_bootstrap_iterations,
            "random_seed": config.pattern_random_seed,
            "min_group_videos": config.pattern_min_group_videos,
            "min_group_channels": config.pattern_min_group_channels,
            "min_niche_count": config.pattern_min_niche_count,
            "success_min_views_per_day": config.pattern_success_min_views_per_day,
        }
        values.update(overrides)
        return cls(**values)

    def parameters(self) -> dict[str, object]:
        data = {name: getattr(self, name) for name in self.__slots__}
        data["feature_definitions"] = dict(FEATURE_DEFINITIONS)
        return data

    def __repr__(self) -> str:
        return f"PatternAnalysisConfig(algorithm_version={self.algorithm_version!r})"


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def stable_unit_hash(text: str) -> float:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(2**64)


def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


def age_bucket(age_days: float) -> str:
    if age_days <= 7:
        return "0-7d"
    if age_days <= 30:
        return "8-30d"
    if age_days <= 90:
        return "31-90d"
    if age_days <= 365:
        return "91-365d"
    return "365d+"


def observation_count_bucket(count: int) -> str:
    if count <= 2:
        return "2"
    if count <= 4:
        return "3-4"
    if count <= 9:
        return "5-9"
    return "10+"


def channel_size_bucket(subscribers: int | None) -> str:
    if subscribers is None:
        return "unknown"
    if subscribers < 1_000:
        return "0-999"
    if subscribers < 10_000:
        return "1k-9.9k"
    if subscribers < 100_000:
        return "10k-99.9k"
    if subscribers < 1_000_000:
        return "100k-999k"
    return "1m+"


@dataclass(frozen=True, slots=True)
class DatasetSample:
    video_id: str
    channel_id: str
    group: str
    split: str
    stratum_key: str
    views_per_day: float
    data_confidence: float
    age_days: float
    age_bucket: str
    format: str
    topic_bucket: str
    language: str
    channel_size_bucket: str
    period_bucket: str
    published_at: datetime
    metadata_snapshot_id: int
    channel_snapshot_id: int | None
    snapshot_ids: tuple[int, ...]
    feature_record_ids: dict[str, int]
    features: dict[str, object]
    quality: dict[str, object] = field(default_factory=dict)

    def as_summary(self) -> dict[str, object]:
        return {
            "video_id": self.video_id,
            "channel_id": self.channel_id,
            "group": self.group,
            "split": self.split,
            "stratum_key": self.stratum_key,
            "views_per_day": _round(self.views_per_day),
            "data_confidence": _round(self.data_confidence),
            "age_days": _round(self.age_days, 3),
            "format": self.format,
            "topic_bucket": self.topic_bucket,
            "language": self.language,
            "channel_size_bucket": self.channel_size_bucket,
            "period_bucket": self.period_bucket,
            "metadata_snapshot_id": self.metadata_snapshot_id,
            "channel_snapshot_id": self.channel_snapshot_id,
            "snapshot_ids": list(self.snapshot_ids),
            "feature_record_ids": dict(self.feature_record_ids),
            "features": dict(self.features),
        }


@dataclass(slots=True)
class PatternDataset:
    as_of: datetime
    built_at: datetime
    config: PatternAnalysisConfig
    samples: list[DatasetSample]
    excluded: list[dict[str, object]]
    matched_controls: dict[str, tuple[str, ...]]
    strata_counts: dict[str, dict[str, int]]
    split_counts: dict[str, dict[str, int]]
    total_videos_considered: int
    input_fingerprint: str
    limitations: list[str]

    def samples_for(self, *, group: str | None = None, split: str | None = None) -> list[DatasetSample]:
        result = self.samples
        if group is not None:
            result = [item for item in result if item.group == group]
        if split is not None:
            result = [item for item in result if item.split == split]
        return result

    def summary(self) -> dict[str, object]:
        excluded_reasons: dict[str, int] = {}
        for item in self.excluded:
            reason = str(item.get("reason") or "unknown")
            excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
        return {
            "as_of": self.as_of.isoformat(),
            "total_videos_considered": self.total_videos_considered,
            "included_videos": len(self.samples),
            "fast_growing_videos": len(self.samples_for(group=GROUP_FAST)),
            "control_videos": len(self.samples_for(group=GROUP_CONTROL)),
            "fast_growing_channels": len(
                {item.channel_id for item in self.samples_for(group=GROUP_FAST)}
            ),
            "control_channels": len(
                {item.channel_id for item in self.samples_for(group=GROUP_CONTROL)}
            ),
            "excluded_count": len(self.excluded),
            "excluded_reasons": excluded_reasons,
            "strata_counts": self.strata_counts,
            "split_counts": self.split_counts,
            "matched_successes": len(self.matched_controls),
            "limitations": list(self.limitations),
        }


def _feature_row_value(result: object, key: str) -> object:
    if isinstance(result, Mapping):
        return result.get(key)
    return None


def _numeric(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


class PatternDatasetBuilder:
    """Loads point-in-time data and builds a matched reproducible dataset."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        analysis_config: PatternAnalysisConfig | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.stage8_config = config or Stage8Config()
        self.analysis_config = analysis_config or PatternAnalysisConfig.from_stage8_config(
            self.stage8_config
        )
        self._clock = clock

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def _select_video_ids(self, as_of: datetime, cfg: PatternAnalysisConfig) -> tuple[list[str], int, list[str]]:
        with self.db.session() as session:
            video_ids = list(
                session.scalars(select(Video.video_id).order_by(Video.video_id.asc())).all()
            )
        total = len(video_ids)
        limitations: list[str] = []
        if total > cfg.max_videos:
            video_ids.sort(key=lambda vid: stable_unit_hash(f"{cfg.random_seed}:{vid}"))
            video_ids = sorted(video_ids[: cfg.max_videos])
            limitations.append(
                f"max_videos_limit:{cfg.max_videos}_of_{total}_considered"
            )
        return video_ids, total, limitations

    def build(
        self, *, as_of: datetime | None = None, config: PatternAnalysisConfig | None = None
    ) -> PatternDataset:
        cfg = config or self.analysis_config
        as_of_utc = to_utc(as_of) if as_of is not None else self._now()
        built_at = self._now()
        if as_of_utc > built_at:
            raise ValueError("as_of must not be in the future relative to calculation time")
        selected_ids, total_considered, limitations = self._select_video_ids(as_of_utc, cfg)
        if not selected_ids:
            return PatternDataset(
                as_of=as_of_utc,
                built_at=built_at,
                config=cfg,
                samples=[],
                excluded=[],
                matched_controls={},
                strata_counts={},
                split_counts={},
                total_videos_considered=total_considered,
                input_fingerprint=hashlib.sha256(canonical_json({
                    "as_of": as_of_utc.isoformat(),
                    "video_ids": [],
                })).hexdigest(),
                limitations=limitations + ["no_videos"],
            )

        window_start = as_of_utc - timedelta(days=cfg.growth_window_days)
        video_rows: dict[str, Video] = {}
        metadata_latest: dict[str, VideoMetadataSnapshot] = {}
        snapshots_by_video: dict[str, list[VideoSnapshot]] = {}
        features_by_video: dict[str, dict[str, VideoFeatureRecord]] = {}
        channel_latest: dict[str, ChannelSnapshot] = {}
        channel_branding: dict[tuple[str, str], dict[str, object]] = {}

        with self.db.session() as session:
            for chunk_start in range(0, len(selected_ids), 400):
                chunk = selected_ids[chunk_start : chunk_start + 400]
                for row in session.scalars(
                    select(Video).where(Video.video_id.in_(chunk))
                ).all():
                    video_rows[row.video_id] = row
                metadata_rows = session.scalars(
                    select(VideoMetadataSnapshot)
                    .where(
                        VideoMetadataSnapshot.video_id.in_(chunk),
                        VideoMetadataSnapshot.captured_at <= as_of_utc,
                    )
                    .order_by(
                        VideoMetadataSnapshot.video_id.asc(),
                        VideoMetadataSnapshot.captured_at.asc(),
                        VideoMetadataSnapshot.id.asc(),
                    )
                ).all()
                for row in metadata_rows:
                    metadata_latest[row.video_id] = row
                snapshot_rows = session.scalars(
                    select(VideoSnapshot)
                    .where(
                        VideoSnapshot.video_id.in_(chunk),
                        VideoSnapshot.captured_at <= as_of_utc,
                        VideoSnapshot.captured_at >= window_start,
                    )
                    .order_by(
                        VideoSnapshot.video_id.asc(),
                        VideoSnapshot.captured_at.asc(),
                        VideoSnapshot.id.asc(),
                    )
                ).all()
                for row in snapshot_rows:
                    snapshots_by_video.setdefault(row.video_id, []).append(row)
                feature_rows = session.scalars(
                    select(VideoFeatureRecord)
                    .where(
                        VideoFeatureRecord.video_id.in_(chunk),
                        VideoFeatureRecord.extracted_at <= as_of_utc,
                        VideoFeatureRecord.strict_as_of_eligible.is_(True),
                        VideoFeatureRecord.input_as_of.is_not(None),
                        VideoFeatureRecord.input_as_of <= as_of_utc,
                    )
                    .order_by(
                        VideoFeatureRecord.video_id.asc(),
                        VideoFeatureRecord.extracted_at.asc(),
                        VideoFeatureRecord.id.asc(),
                    )
                ).all()
                for row in feature_rows:
                    features_by_video.setdefault(row.video_id, {})[
                        row.feature_type
                    ] = row

        channel_ids = sorted(
            {
                (metadata_latest[vid].channel_id or video_rows[vid].channel_id)
                for vid in selected_ids
                if vid in video_rows
                and vid in metadata_latest
                and (metadata_latest[vid].channel_id or video_rows[vid].channel_id)
            }
        )
        with self.db.session() as session:
            for chunk_start in range(0, len(channel_ids), 400):
                chunk = channel_ids[chunk_start : chunk_start + 400]
                rows = session.scalars(
                    select(ChannelSnapshot)
                    .where(
                        ChannelSnapshot.channel_id.in_(chunk),
                        ChannelSnapshot.captured_at <= as_of_utc,
                    )
                    .order_by(
                        ChannelSnapshot.channel_id.asc(),
                        ChannelSnapshot.captured_at.asc(),
                        ChannelSnapshot.id.asc(),
                    )
                ).all()
                for row in rows:
                    channel_latest[row.channel_id] = row
                branding_rows = session.scalars(
                    select(ChannelFeatureRecord)
                    .where(
                        ChannelFeatureRecord.channel_id.in_(chunk),
                        ChannelFeatureRecord.extracted_at <= as_of_utc,
                        ChannelFeatureRecord.strict_as_of_eligible.is_(True),
                        ChannelFeatureRecord.input_as_of.is_not(None),
                        ChannelFeatureRecord.input_as_of <= as_of_utc,
                    )
                    .order_by(
                        ChannelFeatureRecord.channel_id.asc(),
                        ChannelFeatureRecord.image_kind.asc(),
                        ChannelFeatureRecord.extracted_at.asc(),
                        ChannelFeatureRecord.id.asc(),
                    )
                ).all()
                for row in branding_rows:
                    channel_branding[(row.channel_id, row.image_kind)] = {
                        "result": row.result if isinstance(row.result, Mapping) else {},
                        "feature_id": int(row.id),
                    }

        eligible: list[DatasetSample] = []
        excluded: list[dict[str, object]] = []
        for video_id in selected_ids:
            video = video_rows.get(video_id)
            if video is None:
                continue
            metadata = metadata_latest.get(video_id)
            if metadata is None:
                excluded.append(
                    {"video_id": video_id, "reason": "insufficient_data_quality:missing_metadata"}
                )
                continue
            snapshot_rows = snapshots_by_video.get(video_id, [])
            if len(snapshot_rows) < cfg.min_snapshots:
                excluded.append(
                    {"video_id": video_id, "reason": "insufficient_history:snapshots"}
                )
                continue
            first_snapshot = snapshot_rows[0]
            last_snapshot = snapshot_rows[-1]
            if first_snapshot.view_count is None or last_snapshot.view_count is None:
                excluded.append(
                    {"video_id": video_id, "reason": "insufficient_data_quality:missing_views"}
                )
                continue
            if last_snapshot.view_count < first_snapshot.view_count:
                excluded.append(
                    {
                        "video_id": video_id,
                        "reason": "insufficient_data_quality:anomalous_counter_change",
                    }
                )
                continue
            span_hours = (
                to_utc(last_snapshot.captured_at) - to_utc(first_snapshot.captured_at)
            ).total_seconds() / 3600.0
            if span_hours < cfg.min_observation_span_hours:
                excluded.append(
                    {"video_id": video_id, "reason": "insufficient_history:time_span"}
                )
                continue
            views_per_day = (
                (int(last_snapshot.view_count) - int(first_snapshot.view_count))
                / span_hours
                * 24.0
            )
            published_at = video.published_at
            if published_at is None:
                excluded.append(
                    {
                        "video_id": video_id,
                        "reason": "insufficient_data_quality:missing_published_at",
                    }
                )
                continue
            published_at = to_utc(published_at)
            if published_at > as_of_utc:
                excluded.append(
                    {"video_id": video_id, "reason": "future_data:published_at"}
                )
                continue
            format_name = str(metadata.format or "unknown")
            if format_name not in COMPARABLE_FORMATS:
                excluded.append(
                    {"video_id": video_id, "reason": "insufficient_data_quality:unknown_format"}
                )
                continue
            channel_id = metadata.channel_id or video.channel_id
            if not channel_id:
                excluded.append(
                    {"video_id": video_id, "reason": "insufficient_data_quality:missing_channel"}
                )
                continue
            channel_snapshot = channel_latest.get(channel_id)
            subscriber_count = (
                channel_snapshot.subscriber_count if channel_snapshot is not None else None
            )
            features: dict[str, object] = {}
            feature_record_ids: dict[str, int] = {}
            quality_flags: list[str] = []

            # Image features from Stage 8.2 FeatureStore (strict as_of visible).
            color_row = features_by_video.get(video_id, {}).get("image_color_stats")
            if color_row is not None:
                feature_record_ids["image_color_stats"] = int(color_row.id)
                result = color_row.result if isinstance(color_row.result, Mapping) else {}
                mean_rgb = result.get("mean_rgb")
                std_rgb = result.get("std_rgb")
                mean_luma = _numeric(result.get("mean_luma"))
                std_luma = _numeric(result.get("std_luma"))
                mean_sat = _numeric(result.get("mean_saturation"))
                std_sat = _numeric(result.get("std_saturation"))
                for key, value in (
                    ("mean_luma", mean_luma),
                    ("std_luma", std_luma),
                    ("mean_saturation", mean_sat),
                    ("std_saturation", std_sat),
                ):
                    if value is not None:
                        features[key] = _round(value)
                if isinstance(mean_rgb, list) and len(mean_rgb) == 3:
                    for label, value in zip(("mean_r", "mean_g", "mean_b"), mean_rgb):
                        number = _numeric(value)
                        if number is not None:
                            features[label] = _round(number)
                if isinstance(std_rgb, list) and len(std_rgb) == 3:
                    for label, value in zip(("std_r", "std_g", "std_b"), std_rgb):
                        number = _numeric(value)
                        if number is not None:
                            features[label] = _round(number)
                if mean_luma is not None:
                    features["bright_thumbnail"] = mean_luma >= 128.0
                    features["dark_thumbnail"] = mean_luma <= 64.0
                if std_luma is not None:
                    features["high_contrast_thumbnail"] = std_luma >= 50.0
                if mean_sat is not None:
                    features["high_saturation_thumbnail"] = mean_sat >= 128.0
                    features["low_saturation_thumbnail"] = mean_sat <= 64.0
                if (
                    isinstance(mean_rgb, list)
                    and len(mean_rgb) == 3
                    and _numeric(mean_rgb[0]) is not None
                    and _numeric(mean_rgb[2]) is not None
                ):
                    features["warm_thumbnail"] = (
                        float(mean_rgb[0]) - float(mean_rgb[2]) >= 20.0
                    )
                focus = result.get("composition_focus")
                hue_family = result.get("dominant_hue_family")
                style_cluster = result.get("visual_style_cluster")
                if isinstance(focus, str) and focus:
                    features["thumbnail_centered_focus"] = focus == "center"
                    features["thumbnail_rule_of_thirds_focus"] = focus == "rule_of_thirds"
                    features["thumbnail_balanced_composition"] = focus == "balanced"
                if isinstance(hue_family, str) and hue_family:
                    features["dominant_hue_family"] = hue_family
                    features["thumbnail_warm_palette"] = hue_family in {
                        "red", "orange", "yellow_green", "magenta_pink"
                    }
                    features["thumbnail_cool_palette"] = hue_family in {
                        "green", "cyan_blue", "blue_purple"
                    }
                if isinstance(style_cluster, str) and style_cluster:
                    features["visual_style_cluster"] = style_cluster
                for key in (
                    "colorfulness",
                    "edge_density",
                    "center_salience",
                    "skin_tone_share",
                    "center_edge_density",
                    "left_edge_density",
                    "right_edge_density",
                ):
                    number = _numeric(result.get(key))
                    if number is not None:
                        features[key] = _round(number)
                edge_value = _numeric(result.get("edge_density"))
                if edge_value is not None:
                    features["thumbnail_high_edge_density"] = edge_value >= 0.22
                colorfulness_value = _numeric(result.get("colorfulness"))
                if colorfulness_value is not None:
                    features["thumbnail_high_colorfulness"] = colorfulness_value >= 40.0
                skin_value = _numeric(result.get("skin_tone_share"))
                if skin_value is not None:
                    features["thumbnail_person_region"] = skin_value >= 0.05
                    features["thumbnail_person_centered"] = (
                        skin_value >= 0.05 and str(result.get("skin_zone") or "") == "center"
                    )
            else:
                quality_flags.append("missing_color_features")

            hash_row = features_by_video.get(video_id, {}).get("image_perceptual_hash")
            if hash_row is not None:
                feature_record_ids["image_perceptual_hash"] = int(hash_row.id)
                result = hash_row.result if isinstance(hash_row.result, Mapping) else {}
                hash_value = result.get("hash_hex")
                if isinstance(hash_value, str) and hash_value:
                    features["thumbnail_phash"] = hash_value
            else:
                quality_flags.append("missing_hash_features")

            meta_feature_row = features_by_video.get(video_id, {}).get(
                "metadata_text_stats"
            )
            metadata_result = None
            if (
                meta_feature_row is not None
                and meta_feature_row.source_ref == str(metadata.id)
            ):
                feature_record_ids["metadata_text_stats"] = int(meta_feature_row.id)
                if isinstance(meta_feature_row.result, Mapping):
                    metadata_result = meta_feature_row.result
            elif meta_feature_row is not None:
                # A feature computed from an older metadata snapshot must not be
                # mixed with the current snapshot's title/description.
                quality_flags.append("stale_metadata_features_ignored")
            title_stats = compute_text_stats(metadata.title)
            description_stats = compute_text_stats(metadata.description)
            if metadata_result is None:
                quality_flags.append("metadata_features_derived_from_snapshot")
                title_char = title_stats["char_count"]
                title_word = title_stats["word_count"]
                desc_char = description_stats["char_count"]
                desc_word = description_stats["word_count"]
                tags_count = None if metadata.tags is None else len(metadata.tags)
                topic_count = (
                    None
                    if metadata.topic_categories is None
                    else len(metadata.topic_categories)
                )
            else:
                title_char = metadata_result.get("title_char_count")
                title_word = metadata_result.get("title_word_count")
                desc_char = metadata_result.get("description_char_count")
                desc_word = metadata_result.get("description_word_count")
                tags_count = metadata_result.get("tags_count")
                topic_count = metadata_result.get("topic_categories_count")
            for key, value in (
                ("title_char_count", title_char),
                ("title_word_count", title_word),
                ("description_char_count", desc_char),
                ("description_word_count", desc_word),
                ("tags_count", tags_count),
                ("topic_categories_count", topic_count),
            ):
                number = _numeric(value)
                if number is not None:
                    features[key] = number
            title_text = metadata.title
            if isinstance(title_text, str):
                features["title_has_question"] = "?" in title_text
                features["title_has_exclamation"] = "!" in title_text
                features["title_has_digit"] = any(ch.isdigit() for ch in title_text)
                words = re.findall(r"[^\W\d_]+", title_text, flags=re.UNICODE)
                features["title_has_uppercase_word"] = any(
                    word.isupper() and len(word) >= 3 for word in words
                )
            if _numeric(title_char) is not None:
                features["title_long"] = float(title_char) >= 50.0
                features["title_short"] = float(title_char) <= 25.0
            if metadata.description is not None:
                features["description_nonempty"] = len(metadata.description) > 0
            if metadata.topic_categories is not None:
                features["has_topic_categories"] = len(metadata.topic_categories) > 0

            # Content signals derived from the same historical metadata snapshot.
            content_signals = content_metadata_signals(
                metadata.title, metadata.description, metadata.tags, metadata.category_id
            )
            for key, value in content_signals.items():
                if isinstance(value, bool):
                    features[key] = value
            # Optional transcript artifact: only present when actually stored.
            transcript_row = features_by_video.get(video_id, {}).get(
                "transcript_narrative_signals"
            )
            if transcript_row is not None:
                feature_record_ids["transcript_narrative_signals"] = int(transcript_row.id)
                if isinstance(transcript_row.result, Mapping):
                    for key, value in transcript_row.result.items():
                        if str(key).startswith("transcript_") and isinstance(
                            value, (bool, int, float)
                        ):
                            features[str(key)] = value

            # Channel branding features (avatar/banner) from local visual extraction.
            channel_feature_ids: dict[str, int] = {}
            branding_results: dict[str, Mapping[str, object]] = {}
            for kind in ("avatar", "banner"):
                item = channel_branding.get((str(channel_id), kind))
                if item is None:
                    continue
                channel_feature_ids[f"channel_{kind}_visual"] = int(item["feature_id"])
                result_map = item["result"]
                if isinstance(result_map, Mapping):
                    branding_results[kind] = result_map
                    features.update(derive_channel_features(result_map, kind))
            if "avatar" in branding_results and "banner" in branding_results:
                avatar_hue = branding_results["avatar"].get("dominant_hue_family")
                banner_hue = branding_results["banner"].get("dominant_hue_family")
                if isinstance(avatar_hue, str) and avatar_hue and avatar_hue != "neutral":
                    features["channel_branding_hue_consistent"] = avatar_hue == banner_hue
                else:
                    features["channel_branding_hue_consistent"] = False
            if channel_feature_ids:
                feature_record_ids.update(channel_feature_ids)

            if metadata.topic_categories:
                topic_bucket = sorted(str(item) for item in metadata.topic_categories)[0]
            else:
                topic_bucket = str(metadata.category_id or "unknown")
            language = str(metadata.default_language or "unknown").strip().lower() or "unknown"
            age_days = max(0.0, (as_of_utc - published_at).total_seconds() / 86400.0)
            period_bucket = published_at.strftime("%Y-%m")
            size_bucket = channel_size_bucket(subscriber_count)
            if subscriber_count is None:
                quality_flags.append("missing_channel_metrics")
            latest_captured = to_utc(last_snapshot.captured_at)
            latest_age_hours = max(
                0.0, (as_of_utc - latest_captured).total_seconds() / 3600.0
            )
            snapshot_score = min(1.0, max(0.0, (len(snapshot_rows) - 1) / 3.0))
            span_score = min(1.0, span_hours / 24.0)
            if latest_age_hours <= 24.0:
                freshness_score = 1.0
            elif latest_age_hours <= 168.0:
                freshness_score = 0.7
            elif latest_age_hours <= 720.0:
                freshness_score = 0.4
            else:
                freshness_score = 0.1
            completeness_score = max(0.0, 1.0 - 0.25 * len(quality_flags))
            data_confidence = _round(
                0.35 * snapshot_score
                + 0.25 * span_score
                + 0.20 * freshness_score
                + 0.20 * completeness_score
            )
            if data_confidence < cfg.min_data_confidence:
                excluded.append(
                    {
                        "video_id": video_id,
                        "reason": "insufficient_data_quality:low_confidence",
                    }
                )
                continue
            group = GROUP_FAST if views_per_day >= cfg.success_min_views_per_day else GROUP_CONTROL
            history_bucket = observation_count_bucket(len(snapshot_rows))
            stratum_key = "|".join(
                (
                    format_name,
                    age_bucket(age_days),
                    size_bucket,
                    topic_bucket,
                    period_bucket,
                    language,
                    history_bucket,
                )
            )
            eligible.append(
                DatasetSample(
                    video_id=video_id,
                    channel_id=str(channel_id),
                    group=group,
                    split=SPLIT_DISCOVERY,
                    stratum_key=stratum_key,
                    views_per_day=float(views_per_day),
                    data_confidence=data_confidence,
                    age_days=age_days,
                    age_bucket=age_bucket(age_days),
                    format=format_name,
                    topic_bucket=topic_bucket,
                    language=language,
                    channel_size_bucket=size_bucket,
                    period_bucket=period_bucket,
                    published_at=published_at,
                    metadata_snapshot_id=int(metadata.id),
                    channel_snapshot_id=(
                        int(channel_snapshot.id)
                        if channel_snapshot is not None
                        else None
                    ),
                    snapshot_ids=tuple(int(row.id) for row in snapshot_rows),
                    feature_record_ids=feature_record_ids,
                    features=features,
                    quality={
                        "reasons": quality_flags,
                        "snapshot_count": len(snapshot_rows),
                        "observation_span_hours": _round(span_hours, 3),
                        "latest_snapshot_age_hours": _round(latest_age_hours, 3),
                        "subscriber_count": subscriber_count,
                        "format_is_estimate": bool(metadata.format_is_estimate),
                    },
                )
            )

        # Matched strata require at least one success and one control.
        strata_counts: dict[str, dict[str, int]] = {}
        for sample in eligible:
            bucket = strata_counts.setdefault(
                sample.stratum_key, {GROUP_FAST: 0, GROUP_CONTROL: 0}
            )
            bucket[sample.group] = bucket.get(sample.group, 0) + 1
        matched_strata = {
            key
            for key, counts in strata_counts.items()
            if counts.get(GROUP_FAST, 0) >= 1 and counts.get(GROUP_CONTROL, 0) >= 1
        }
        matched_samples: list[DatasetSample] = []
        for sample in eligible:
            if sample.stratum_key in matched_strata:
                matched_samples.append(sample)
            else:
                excluded.append(
                    {
                        "video_id": sample.video_id,
                        "reason": "unmatched_stratum:no_matched_control_or_success",
                    }
                )

        # Deterministic grouped holdout split per group/channel.
        channels_by_group: dict[str, list[str]] = {GROUP_FAST: [], GROUP_CONTROL: []}
        for sample in matched_samples:
            if sample.channel_id not in channels_by_group[sample.group]:
                channels_by_group[sample.group].append(sample.channel_id)
        holdout_channels: set[str] = set()
        if cfg.holdout_fraction > 0:
            for group, channels in channels_by_group.items():
                ordered = sorted(
                    channels,
                    key=lambda ch: hashlib.sha256(
                        f"{cfg.random_seed}:{group}:{ch}".encode("utf-8")
                    ).hexdigest(),
                )
                if len(ordered) >= 2:
                    holdout_count = max(1, int(math.ceil(len(ordered) * cfg.holdout_fraction)))
                    holdout_count = min(holdout_count, len(ordered) - 1)
                    holdout_channels.update(ordered[:holdout_count])
        split_samples: list[DatasetSample] = []
        for sample in matched_samples:
            split = SPLIT_HOLDOUT if sample.channel_id in holdout_channels else SPLIT_DISCOVERY
            split_samples.append(
                DatasetSample(
                    video_id=sample.video_id,
                    channel_id=sample.channel_id,
                    group=sample.group,
                    split=split,
                    stratum_key=sample.stratum_key,
                    views_per_day=sample.views_per_day,
                    data_confidence=sample.data_confidence,
                    age_days=sample.age_days,
                    age_bucket=sample.age_bucket,
                    format=sample.format,
                    topic_bucket=sample.topic_bucket,
                    language=sample.language,
                    channel_size_bucket=sample.channel_size_bucket,
                    period_bucket=sample.period_bucket,
                    published_at=sample.published_at,
                    metadata_snapshot_id=sample.metadata_snapshot_id,
                    channel_snapshot_id=sample.channel_snapshot_id,
                    snapshot_ids=sample.snapshot_ids,
                    feature_record_ids=sample.feature_record_ids,
                    features=sample.features,
                    quality=sample.quality,
                )
            )

        matched_controls: dict[str, tuple[str, ...]] = {}
        controls_by_stratum: dict[str, list[str]] = {}
        for sample in split_samples:
            if sample.group == GROUP_CONTROL:
                controls_by_stratum.setdefault(sample.stratum_key, []).append(
                    sample.video_id
                )
        for sample in split_samples:
            if sample.group == GROUP_FAST:
                matched_controls[sample.video_id] = tuple(
                    sorted(controls_by_stratum.get(sample.stratum_key, []))
                )

        split_counts: dict[str, dict[str, int]] = {}
        for sample in split_samples:
            bucket = split_counts.setdefault(
                sample.split, {GROUP_FAST: 0, GROUP_CONTROL: 0}
            )
            bucket[sample.group] = bucket.get(sample.group, 0) + 1
        for split_name in (SPLIT_DISCOVERY, SPLIT_HOLDOUT):
            if split_name not in split_counts:
                limitations.append(f"holdout_split_empty:{split_name}")
            else:
                counts = split_counts[split_name]
                if counts.get(GROUP_FAST, 0) == 0 or counts.get(GROUP_CONTROL, 0) == 0:
                    limitations.append(f"holdout_split_missing_group:{split_name}")

        fingerprint_payload = {
            "as_of": as_of_utc.isoformat(),
            "video_count": total_considered,
            "samples": [
                {
                    "video_id": sample.video_id,
                    "channel_id": sample.channel_id,
                    "group": sample.group,
                    "stratum_key": sample.stratum_key,
                    "snapshot_ids": list(sample.snapshot_ids),
                    "metadata_snapshot_id": sample.metadata_snapshot_id,
                    "channel_snapshot_id": sample.channel_snapshot_id,
                    "feature_record_ids": sample.feature_record_ids,
                    "features": sample.features,
                    "views_per_day": _round(sample.views_per_day),
                    "data_confidence": sample.data_confidence,
                }
                for sample in sorted(split_samples, key=lambda item: item.video_id)
            ],
            "excluded": sorted(
                (
                    {"video_id": item.get("video_id"), "reason": item.get("reason")}
                    for item in excluded
                ),
                key=lambda item: (str(item.get("video_id")), str(item.get("reason"))),
            ),
        }
        input_fingerprint = hashlib.sha256(
            canonical_json(fingerprint_payload)
        ).hexdigest()
        if not split_samples:
            limitations.append("no_matched_samples")
        elif (
            len([sample for sample in split_samples if sample.group == GROUP_FAST])
            < cfg.min_group_videos
            or len([sample for sample in split_samples if sample.group == GROUP_CONTROL])
            < cfg.min_group_videos
        ):
            limitations.append("minimum_group_size_not_met")
        return PatternDataset(
            as_of=as_of_utc,
            built_at=built_at,
            config=cfg,
            samples=split_samples,
            excluded=excluded,
            matched_controls=matched_controls,
            strata_counts=strata_counts,
            split_counts=split_counts,
            total_videos_considered=total_considered,
            input_fingerprint=input_fingerprint,
            limitations=limitations,
        )


__all__ = [
    "BOOLEAN_FEATURES",
    "CATEGORICAL_CANDIDATE_FEATURES",
    "COMPARABLE_FORMATS",
    "DatasetSample",
    "FEATURE_DEFINITIONS",
    "GROUP_CONTROL",
    "GROUP_FAST",
    "NUMERIC_FEATURES",
    "PatternAnalysisConfig",
    "PatternDataset",
    "PatternDatasetBuilder",
    "SPLIT_DISCOVERY",
    "SPLIT_HOLDOUT",
    "age_bucket",
    "canonical_json",
    "channel_size_bucket",
    "stable_unit_hash",
]
