from __future__ import annotations

from dataclasses import asdict, dataclass

TREND_ALGORITHM_VERSION = "stage4-trends-v1"

TREND_WINDOWS: tuple[tuple[str, float], ...] = (
    ("24h", 24.0),
    ("7d", 168.0),
    ("30d", 720.0),
)
TREND_WINDOW_HOURS = dict(TREND_WINDOWS)

TREND_STATUSES = (
    "emerging",
    "growing",
    "established",
    "declining",
    "insufficient_data",
)


def _non_negative(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")


def _positive(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{name} must be a positive number")


def _bounded(name: str, value: float, low: float, high: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")


def _integer(name: str, value: int, minimum: int, maximum: int | None = None) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}")


@dataclass(frozen=True, slots=True)
class TrendConfig:
    """All thresholds and weights of the Stage 4 Trend Discovery Engine."""

    # Scope and grouping
    lookback_days: int = 60
    min_videos_per_trend: int = 3
    min_channels_per_trend: int = 2
    min_title_signal_units: float = 2.0
    min_shared_tags_for_signal: int = 2
    min_edge_score: float = 2.5
    keyword_weight: float = 1.0
    phrase_weight: float = 2.0
    tag_weight: float = 1.5
    category_bonus: float = 1.0
    format_bonus: float = 0.5
    language_bonus: float = 0.5
    duration_bonus: float = 0.25
    duration_tolerance_ratio: float = 0.25
    min_token_length: int = 2
    signature_terms: int = 5
    extra_stopwords: tuple[str, ...] = ()

    # Windows and Trend Score
    primary_window: str = "7d"
    weight_content_growth: float = 0.20
    weight_view_growth: float = 0.20
    weight_channel_spread: float = 0.20
    weight_outlier_density: float = 0.15
    weight_recency: float = 0.10
    weight_data_confidence: float = 0.15
    emergence_scale_publications: float = 5.0
    view_growth_scale_views_per_day: float = 100.0
    outlier_density_full: float = 0.5
    recency_24h_weight: float = 0.4
    spread_channel_target: float = 5.0
    spread_channels_weight: float = 0.40
    spread_new_channels_weight: float = 0.25
    spread_diversity_weight: float = 0.35
    min_data_confidence: float = 0.35

    # State thresholds
    emerging_min_score: float = 45.0
    growing_min_score: float = 55.0
    established_min_score: float = 50.0
    established_min_publications_30d: int = 8
    established_min_retention_ratio: float = 0.8

    # Analytics parameters used only as inputs to trend metrics
    min_video_confidence: float = 0.5
    outlier_threshold: float = 3.5
    rapid_velocity_per_hour: float = 100.0

    def __post_init__(self) -> None:
        _integer("lookback_days", self.lookback_days, 60, 3650)
        _integer("min_videos_per_trend", self.min_videos_per_trend, 1)
        _integer("min_channels_per_trend", self.min_channels_per_trend, 1)
        _positive("min_title_signal_units", self.min_title_signal_units)
        _integer("min_shared_tags_for_signal", self.min_shared_tags_for_signal, 1)
        _positive("min_edge_score", self.min_edge_score)
        for name in (
            "keyword_weight",
            "phrase_weight",
            "tag_weight",
            "category_bonus",
            "format_bonus",
            "language_bonus",
            "duration_bonus",
        ):
            _non_negative(name, getattr(self, name))
        _bounded("duration_tolerance_ratio", self.duration_tolerance_ratio, 0.0, 1.0)
        _integer("min_token_length", self.min_token_length, 1, 20)
        _integer("signature_terms", self.signature_terms, 1, 50)
        if not isinstance(self.extra_stopwords, tuple) or not all(
            isinstance(word, str) for word in self.extra_stopwords
        ):
            raise ValueError("extra_stopwords must be a tuple of strings")
        if self.primary_window not in TREND_WINDOW_HOURS:
            raise ValueError("primary_window must be one of: " + ", ".join(TREND_WINDOW_HOURS))
        weights = (
            self.weight_content_growth,
            self.weight_view_growth,
            self.weight_channel_spread,
            self.weight_outlier_density,
            self.weight_recency,
            self.weight_data_confidence,
        )
        for name in (
            "weight_content_growth",
            "weight_view_growth",
            "weight_channel_spread",
            "weight_outlier_density",
            "weight_recency",
            "weight_data_confidence",
        ):
            _non_negative(name, getattr(self, name))
        if sum(weights) <= 0:
            raise ValueError("at least one Trend Score weight must be positive")
        _positive("emergence_scale_publications", self.emergence_scale_publications)
        _positive("view_growth_scale_views_per_day", self.view_growth_scale_views_per_day)
        _bounded("outlier_density_full", self.outlier_density_full, 1e-9, 1.0)
        _bounded("recency_24h_weight", self.recency_24h_weight, 0.0, 1.0)
        _positive("spread_channel_target", self.spread_channel_target)
        spread_weights = (
            self.spread_channels_weight,
            self.spread_new_channels_weight,
            self.spread_diversity_weight,
        )
        for name in (
            "spread_channels_weight",
            "spread_new_channels_weight",
            "spread_diversity_weight",
        ):
            _non_negative(name, getattr(self, name))
        if sum(spread_weights) <= 0:
            raise ValueError("at least one channel-spread weight must be positive")
        _bounded("min_data_confidence", self.min_data_confidence, 0.0, 1.0)
        for name in (
            "emerging_min_score",
            "growing_min_score",
            "established_min_score",
        ):
            _bounded(name, getattr(self, name), 0.0, 100.0)
        _integer("established_min_publications_30d", self.established_min_publications_30d, 1)
        _bounded("established_min_retention_ratio", self.established_min_retention_ratio, 0.0, 10.0)
        _bounded("min_video_confidence", self.min_video_confidence, 0.0, 1.0)
        _positive("outlier_threshold", self.outlier_threshold)
        _non_negative("rapid_velocity_per_hour", self.rapid_velocity_per_hour)

    @property
    def primary_window_hours(self) -> float:
        return TREND_WINDOW_HOURS[self.primary_window]

    def weight_map(self) -> dict[str, float]:
        raw = {
            "content_growth": float(self.weight_content_growth),
            "view_growth": float(self.weight_view_growth),
            "channel_spread": float(self.weight_channel_spread),
            "outlier_density": float(self.weight_outlier_density),
            "recency": float(self.weight_recency),
            "data_confidence": float(self.weight_data_confidence),
        }
        total = sum(raw.values())
        return {name: value / total for name, value in raw.items()}

    def parameters(self) -> dict[str, object]:
        data = asdict(self)
        data["extra_stopwords"] = list(self.extra_stopwords)
        data["windows_hours"] = dict(TREND_WINDOWS)
        data["primary_window_hours"] = self.primary_window_hours
        data["normalized_weights"] = self.weight_map()
        return data
