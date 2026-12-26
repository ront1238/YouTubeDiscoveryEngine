from __future__ import annotations

from dataclasses import asdict, dataclass

OPPORTUNITY_ALGORITHM_VERSION = "stage5-opportunities-v1"

OPPORTUNITY_COMPONENTS = (
    "trend_momentum",
    "competition_level",
    "newcomer_success",
    "entry_accessibility",
    "market_stability",
    "data_confidence",
)
POTENTIAL_COMPONENTS = (
    "trend_momentum",
    "competition_level",
    "newcomer_success",
    "entry_accessibility",
    "market_stability",
)

OPPORTUNITY_CATEGORIES = (
    "exceptional",
    "high",
    "moderate",
    "low",
    "insufficient_data",
)

NEWCOMER_CATEGORIES = (
    "verified_new",
    "small_channel",
    "recently_observed",
    "unknown",
)


def _number(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    return float(value)


def _non_negative(name: str, value: float) -> None:
    if _number(name, value) < 0:
        raise ValueError(f"{name} must be a non-negative number")


def _positive(name: str, value: float) -> None:
    if _number(name, value) <= 0:
        raise ValueError(f"{name} must be a positive number")


def _bounded(name: str, value: float, low: float, high: float) -> None:
    number = _number(name, value)
    if not low <= number <= high:
        raise ValueError(f"{name} must be between {low} and {high}")


def _integer(name: str, value: int, minimum: int, maximum: int | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")


def _weight_group(prefix: str, weights: dict[str, float]) -> None:
    for name, value in weights.items():
        _non_negative(f"{prefix}{name}", value)
    if sum(float(value) for value in weights.values()) <= 0:
        raise ValueError(f"at least one {prefix}* weight must be positive")


@dataclass(frozen=True, slots=True)
class OpportunityConfig:
    """All configurable weights, thresholds and scales of Stage 5.

    Every component score is normalized to 0-100 and oriented so that a higher
    value is more favourable for a new channel. For ``competition_level`` the
    stored component is therefore "competition favouring entry" (100 - pressure);
    the raw pressure is kept in the component details.
    """

    # Declared component weights (normalized in weight_map()).
    weight_trend_momentum: float = 0.20
    weight_competition_level: float = 0.20
    weight_newcomer_success: float = 0.20
    weight_entry_accessibility: float = 0.15
    weight_market_stability: float = 0.10
    weight_data_confidence: float = 0.15

    required_components: tuple[str, ...] = (
        "trend_momentum",
        "competition_level",
        "data_confidence",
    )
    min_available_potential_components: int = 2

    # Final categories and confidence gates.
    exceptional_min_score: float = 80.0
    high_min_score: float = 65.0
    moderate_min_score: float = 45.0
    exceptional_min_confidence: float = 0.70
    high_min_confidence: float = 0.55
    moderate_min_confidence: float = 0.40
    insufficient_confidence_threshold: float = 0.30
    low_confidence_threshold: float = 0.50
    low_confidence_score_cap: float = 55.0
    moderate_confidence_threshold: float = 0.65
    moderate_confidence_score_cap: float = 70.0
    coverage_cap_enabled: bool = True
    exceptional_requires_full_coverage: bool = True

    # A. Trend Momentum.
    momentum_weight_trend_score: float = 0.30
    momentum_weight_publication_change: float = 0.15
    momentum_weight_view_change: float = 0.15
    momentum_weight_velocity: float = 0.15
    momentum_weight_acceleration: float = 0.10
    momentum_weight_recency: float = 0.15
    momentum_velocity_target_per_hour: float = 100.0
    momentum_emergence_scale_publications: float = 5.0
    momentum_view_growth_scale_views_per_day: float = 100.0

    # B. Competition.
    competition_weight_hhi: float = 0.25
    competition_weight_top3_views: float = 0.20
    competition_weight_top3_publications: float = 0.15
    competition_weight_publication_volume: float = 0.20
    competition_weight_channel_count: float = 0.10
    competition_weight_rate_growth: float = 0.10
    competition_full_channel_count: float = 20.0
    competition_full_publication_rate_per_day: float = 5.0
    competition_views_window_days: int = 30
    competition_min_views_span_hours: float = 1.0
    competition_normalize_partial_views: bool = True

    # C. Newcomers.
    verified_new_max_age_days: int = 180
    small_channel_max_subscribers: int = 100_000
    recently_observed_max_days: int = 30
    newcomer_weight_successful_channel_share: float = 0.30
    newcomer_weight_outlier_rate: float = 0.25
    newcomer_weight_repeat_success: float = 0.20
    newcomer_weight_view_dynamics: float = 0.15
    newcomer_weight_presence: float = 0.10
    newcomer_target_channels: float = 3.0
    newcomer_target_success_rate: float = 0.25
    newcomer_target_successful_channel_share: float = 0.50
    newcomer_target_repeat_success_share: float = 0.20
    repeat_success_min_videos: int = 2

    # D. Entry Accessibility (observable metadata only).
    entry_weight_duration: float = 0.30
    entry_weight_format_focus: float = 0.20
    entry_weight_format_diversity: float = 0.10
    entry_weight_cadence: float = 0.15
    entry_weight_small_channel_success: float = 0.25
    entry_comfortable_duration_seconds: float = 600.0
    entry_zero_accessibility_duration_seconds: float = 3600.0
    entry_cadence_barrier_per_day: float = 5.0
    entry_target_successful_small_channels: float = 2.0

    # E. Market Stability.
    stability_weight_consistency: float = 0.35
    stability_weight_retention_30d: float = 0.35
    stability_weight_non_fade: float = 0.30
    stability_emergence_scale_publications: float = 5.0
    stability_no_history_cap: float = 40.0
    stability_severe_fade_threshold: float = 0.50
    stability_fade_weight_recent: float = 0.30
    stability_fade_weight_publication: float = 0.25
    stability_fade_weight_velocity: float = 0.25
    stability_fade_weight_rate_slowdown: float = 0.20

    # F. Data Confidence (Evidence Confidence 0..1).
    confidence_weight_observations: float = 0.20
    confidence_weight_freshness: float = 0.15
    confidence_weight_history: float = 0.15
    confidence_weight_channels: float = 0.15
    confidence_weight_metadata: float = 0.15
    confidence_weight_channel_data: float = 0.10
    confidence_weight_evaluability: float = 0.10
    confidence_observation_span_target_hours: float = 24.0
    confidence_channel_target: int = 3
    confidence_stale_after_hours: float = 24.0
    confidence_required_channels: int = 2
    confidence_low_metadata_threshold: float = 0.50
    confidence_min_two_snapshot_share: float = 0.50
    confidence_cap_no_observations: float = 0.10
    confidence_cap_insufficient_observations: float = 0.20
    confidence_cap_partial_observation_depth: float = 0.50
    confidence_cap_stale_snapshots: float = 0.45
    confidence_cap_missing_metadata: float = 0.40
    confidence_cap_few_independent_channels: float = 0.35
    confidence_cap_limited_history: float = 0.50
    confidence_cap_missing_channel_snapshots: float = 0.75
    confidence_cap_missing_channel_creation_dates: float = 0.80

    def __post_init__(self) -> None:
        weight_fields = (
            "weight_trend_momentum",
            "weight_competition_level",
            "weight_newcomer_success",
            "weight_entry_accessibility",
            "weight_market_stability",
            "weight_data_confidence",
        )
        for name in weight_fields:
            _non_negative(name, getattr(self, name))
        if sum(float(getattr(self, name)) for name in weight_fields) <= 0:
            raise ValueError("at least one component weight must be positive")
        if not isinstance(self.required_components, tuple) or not all(
            isinstance(name, str) and name in OPPORTUNITY_COMPONENTS
            for name in self.required_components
        ):
            raise ValueError(
                "required_components must be a tuple of: "
                + ", ".join(OPPORTUNITY_COMPONENTS)
            )
        if "data_confidence" not in self.required_components:
            raise ValueError("data_confidence must be a required component")
        _integer(
            "min_available_potential_components",
            self.min_available_potential_components,
            1,
            len(POTENTIAL_COMPONENTS),
        )

        for name in (
            "exceptional_min_score",
            "high_min_score",
            "moderate_min_score",
            "low_confidence_score_cap",
            "moderate_confidence_score_cap",
            "stability_no_history_cap",
        ):
            _bounded(name, getattr(self, name), 0.0, 100.0)
        if not (
            self.exceptional_min_score
            >= self.high_min_score
            >= self.moderate_min_score
        ):
            raise ValueError(
                "score thresholds must satisfy exceptional >= high >= moderate"
            )
        for name in (
            "exceptional_min_confidence",
            "high_min_confidence",
            "moderate_min_confidence",
            "insufficient_confidence_threshold",
            "low_confidence_threshold",
            "moderate_confidence_threshold",
            "confidence_low_metadata_threshold",
        ):
            _bounded(name, getattr(self, name), 0.0, 1.0)
        if not (
            self.exceptional_min_confidence
            >= self.high_min_confidence
            >= self.moderate_min_confidence
        ):
            raise ValueError(
                "confidence thresholds must satisfy exceptional >= high >= moderate"
            )
        if not (
            self.insufficient_confidence_threshold
            <= self.low_confidence_threshold
            <= self.moderate_confidence_threshold
        ):
            raise ValueError(
                "confidence thresholds must satisfy insufficient <= low <= moderate"
            )
        if self.low_confidence_score_cap > self.moderate_confidence_score_cap:
            raise ValueError("low_confidence_score_cap must not exceed moderate cap")
        if not isinstance(self.coverage_cap_enabled, bool):
            raise ValueError("coverage_cap_enabled must be a boolean")
        if not isinstance(self.exceptional_requires_full_coverage, bool):
            raise ValueError("exceptional_requires_full_coverage must be a boolean")

        _weight_group(
            "momentum_weight_",
            {
                "trend_score": self.momentum_weight_trend_score,
                "publication_change": self.momentum_weight_publication_change,
                "view_change": self.momentum_weight_view_change,
                "velocity": self.momentum_weight_velocity,
                "acceleration": self.momentum_weight_acceleration,
                "recency": self.momentum_weight_recency,
            },
        )
        _positive("momentum_velocity_target_per_hour", self.momentum_velocity_target_per_hour)
        _positive(
            "momentum_emergence_scale_publications",
            self.momentum_emergence_scale_publications,
        )
        _positive(
            "momentum_view_growth_scale_views_per_day",
            self.momentum_view_growth_scale_views_per_day,
        )

        _weight_group(
            "competition_weight_",
            {
                "hhi": self.competition_weight_hhi,
                "top3_views": self.competition_weight_top3_views,
                "top3_publications": self.competition_weight_top3_publications,
                "publication_volume": self.competition_weight_publication_volume,
                "channel_count": self.competition_weight_channel_count,
                "rate_growth": self.competition_weight_rate_growth,
            },
        )
        _positive("competition_full_channel_count", self.competition_full_channel_count)
        _positive(
            "competition_full_publication_rate_per_day",
            self.competition_full_publication_rate_per_day,
        )
        _integer("competition_views_window_days", self.competition_views_window_days, 1, 3650)
        _positive("competition_min_views_span_hours", self.competition_min_views_span_hours)
        if not isinstance(self.competition_normalize_partial_views, bool):
            raise ValueError("competition_normalize_partial_views must be a boolean")

        _integer("verified_new_max_age_days", self.verified_new_max_age_days, 1, 36500)
        _integer(
            "small_channel_max_subscribers",
            self.small_channel_max_subscribers,
            0,
        )
        _integer("recently_observed_max_days", self.recently_observed_max_days, 1, 36500)
        _integer("repeat_success_min_videos", self.repeat_success_min_videos, 2)
        _weight_group(
            "newcomer_weight_",
            {
                "successful_channel_share": self.newcomer_weight_successful_channel_share,
                "outlier_rate": self.newcomer_weight_outlier_rate,
                "repeat_success": self.newcomer_weight_repeat_success,
                "view_dynamics": self.newcomer_weight_view_dynamics,
                "presence": self.newcomer_weight_presence,
            },
        )
        for name in (
            "newcomer_target_channels",
            "newcomer_target_success_rate",
            "newcomer_target_successful_channel_share",
            "newcomer_target_repeat_success_share",
        ):
            _positive(name, getattr(self, name))

        _weight_group(
            "entry_weight_",
            {
                "duration": self.entry_weight_duration,
                "format_focus": self.entry_weight_format_focus,
                "format_diversity": self.entry_weight_format_diversity,
                "cadence": self.entry_weight_cadence,
                "small_channel_success": self.entry_weight_small_channel_success,
            },
        )
        _positive(
            "entry_comfortable_duration_seconds",
            self.entry_comfortable_duration_seconds,
        )
        _positive(
            "entry_zero_accessibility_duration_seconds",
            self.entry_zero_accessibility_duration_seconds,
        )
        if (
            self.entry_zero_accessibility_duration_seconds
            <= self.entry_comfortable_duration_seconds
        ):
            raise ValueError(
                "entry_zero_accessibility_duration_seconds must be greater than "
                "entry_comfortable_duration_seconds"
            )
        _positive("entry_cadence_barrier_per_day", self.entry_cadence_barrier_per_day)
        _positive(
            "entry_target_successful_small_channels",
            self.entry_target_successful_small_channels,
        )

        _weight_group(
            "stability_weight_",
            {
                "consistency": self.stability_weight_consistency,
                "retention_30d": self.stability_weight_retention_30d,
                "non_fade": self.stability_weight_non_fade,
            },
        )
        _weight_group(
            "stability_fade_weight_",
            {
                "recent": self.stability_fade_weight_recent,
                "publication": self.stability_fade_weight_publication,
                "velocity": self.stability_fade_weight_velocity,
                "rate_slowdown": self.stability_fade_weight_rate_slowdown,
            },
        )
        _positive(
            "stability_emergence_scale_publications",
            self.stability_emergence_scale_publications,
        )
        _bounded("stability_severe_fade_threshold", self.stability_severe_fade_threshold, 0.0, 1.0)

        _weight_group(
            "confidence_weight_",
            {
                "observations": self.confidence_weight_observations,
                "freshness": self.confidence_weight_freshness,
                "history": self.confidence_weight_history,
                "channels": self.confidence_weight_channels,
                "metadata": self.confidence_weight_metadata,
                "channel_data": self.confidence_weight_channel_data,
                "evaluability": self.confidence_weight_evaluability,
            },
        )
        _positive(
            "confidence_observation_span_target_hours",
            self.confidence_observation_span_target_hours,
        )
        _integer("confidence_channel_target", self.confidence_channel_target, 1)
        _positive("confidence_stale_after_hours", self.confidence_stale_after_hours)
        _integer("confidence_required_channels", self.confidence_required_channels, 2)
        _bounded(
            "confidence_min_two_snapshot_share",
            self.confidence_min_two_snapshot_share,
            0.0,
            1.0,
        )
        for name in (
            "confidence_cap_no_observations",
            "confidence_cap_insufficient_observations",
            "confidence_cap_partial_observation_depth",
            "confidence_cap_stale_snapshots",
            "confidence_cap_missing_metadata",
            "confidence_cap_few_independent_channels",
            "confidence_cap_limited_history",
            "confidence_cap_missing_channel_snapshots",
            "confidence_cap_missing_channel_creation_dates",
        ):
            _bounded(name, getattr(self, name), 0.0, 1.0)

    def weight_map(self) -> dict[str, float]:
        raw = {
            "trend_momentum": float(self.weight_trend_momentum),
            "competition_level": float(self.weight_competition_level),
            "newcomer_success": float(self.weight_newcomer_success),
            "entry_accessibility": float(self.weight_entry_accessibility),
            "market_stability": float(self.weight_market_stability),
            "data_confidence": float(self.weight_data_confidence),
        }
        total = sum(raw.values())
        return {name: value / total for name, value in raw.items()}

    def parameters(self) -> dict[str, object]:
        data = asdict(self)
        data["required_components"] = list(self.required_components)
        data["normalized_weights"] = self.weight_map()
        return data
