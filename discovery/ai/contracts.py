from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from discovery.timeutils import to_utc

MONEY_LIMIT = Decimal("1000000000000")
MONEY_MAX_SCALE = 6

OBSERVABLE_PATTERN_ELEMENTS = ("format", "duration", "title_angle", "cadence")
UNVERIFIABLE_PATTERN_ELEMENTS = ("audience", "mechanic", "language", "category")
DEFAULT_MULTI_SOURCE_TARGET_CLUSTERS = 5
DEFAULT_MULTI_SOURCE_THRESHOLDS = {"same_jaccard": 0.30, "same_containment": 0.60}
MARKET_CONTEXT_KEYS = frozenset(
    {
        "opportunity_score",
        "opportunity_category",
        "potential_score",
        "evidence_confidence",
        "trend_score",
        "trend_id",
        "opportunity_id",
        "as_of",
        "source",
        "notes",
    }
)
DEFAULT_PRIORITY_WEIGHTS: dict[str, float] = {
    "pattern_alignment": 0.25,
    "pattern_quality": 0.20,
    "originality_differentiation": 0.20,
    "audience_fit": 0.15,
    "evidence_quality": 0.10,
    "uncertainty_data_gaps": 0.10,
}
REQUIRED_PRIORITY_CRITERIA = (
    "pattern_alignment",
    "pattern_quality",
    "originality_differentiation",
)
GROUNDING_VALIDITY_BY_STATUS = {
    "verified": 1.0,
    "unverified_claim": 0.5,
    "invalid_grounding": 0.0,
}
TERMINAL_CALL_STATUSES = frozenset(
    {"completed", "failed", "rate_limited", "invalid_response"}
)


def _to_utc_datetime(value: object) -> datetime:
    if not isinstance(value, (datetime, str)):
        raise ValueError("timestamp must be datetime or ISO-8601 string")
    try:
        return to_utc(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid UTC timestamp") from exc


def _strict_number(value: object, *, low: float, high: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("value must be a number, not bool/string")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("value must be finite")
    if number < low or (high is not None and number > high):
        bounds = f"[{low}, {high}]" if high is not None else f">= {low}"
        raise ValueError(f"value must be in {bounds}")
    return number


def _confidence_value(value: object) -> float:
    return _strict_number(value, low=0.0, high=1.0)


def _score_value(value: object) -> float:
    return _strict_number(value, low=0.0, high=100.0)


def _non_negative_float(value: object) -> float:
    return _strict_number(value, low=0.0)


def _strict_int(value: object, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("value must be an integer, not bool")
    if value < minimum:
        raise ValueError(f"value must be >= {minimum}")
    return value


def _non_negative_int(value: object) -> int:
    return _strict_int(value, minimum=0)


def _positive_int(value: object) -> int:
    return _strict_int(value, minimum=1)


def _validate_money_decimal(parsed: Decimal) -> Decimal:
    if not parsed.is_finite() or parsed < 0:
        raise ValueError("money value must be a finite non-negative Decimal")
    if parsed >= MONEY_LIMIT:
        raise ValueError("money value must fit Numeric(18,6): at most 12 integer digits")
    exponent = parsed.normalize().as_tuple().exponent
    if isinstance(exponent, int) and exponent < -MONEY_MAX_SCALE:
        raise ValueError("money value must have at most 6 decimal places")
    if parsed == 0:
        return Decimal("0")
    return parsed


def _money_value(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("money values must be Decimal/int/string, not bool or float")
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("invalid Decimal money value") from exc
    return _validate_money_decimal(parsed)


UtcDateTime = Annotated[datetime, BeforeValidator(_to_utc_datetime)]
Confidence = Annotated[float, BeforeValidator(_confidence_value)]
Score100 = Annotated[float, BeforeValidator(_score_value)]
NonNegativeFloat = Annotated[float, BeforeValidator(_non_negative_float)]
NonNegativeInt = Annotated[int, BeforeValidator(_non_negative_int)]
PositiveInt = Annotated[int, BeforeValidator(_positive_int)]
Money = Annotated[Decimal | None, BeforeValidator(_money_value)]
QualitativeConfidence = Literal["low", "medium", "high"]


class Contract(BaseModel):
    """Strict typed contract: unknown fields, NaN/inf and invalid values are rejected."""

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        allow_inf_nan=False,
    )


class AnalysisTarget(Contract):
    type: Literal["trend", "opportunity", "format", "channel", "video", "portfolio"]
    id: str = Field(min_length=1)
    key: str = Field(min_length=1)
    label: str | None = None


class EvidenceReference(Contract):
    evidence_id: str = Field(min_length=1)
    evidence_type: str = Field(min_length=1)
    source: str = Field(min_length=1)
    value: Any = None
    unit: str | None = None
    video_ids: list[str] = Field(default_factory=list)
    snapshot_ids: list[NonNegativeInt] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class EvidenceBundle(Contract):
    target: AnalysisTarget
    as_of: UtcDateTime
    calculated_at: UtcDateTime
    trend_id: PositiveInt | None = None
    trend_run_id: PositiveInt | None = None
    opportunity_id: PositiveInt | None = None
    opportunity_run_id: PositiveInt | None = None
    analytics_run_id: PositiveInt | None = None
    video_ids: list[str] = Field(default_factory=list)
    video_snapshot_ids: list[NonNegativeInt] = Field(default_factory=list)
    metadata_snapshot_ids: list[NonNegativeInt] = Field(default_factory=list)
    channel_snapshot_ids: list[NonNegativeInt] = Field(default_factory=list)
    channel_metadata_snapshot_ids: list[NonNegativeInt] = Field(default_factory=list)
    content_artifact_ids: list[NonNegativeInt] = Field(default_factory=list)
    evidence: list[EvidenceReference] = Field(default_factory=list)
    evidence_fingerprint: str = Field(min_length=1)
    evidence_confidence: Confidence | None = None
    confidence_components: dict[str, Confidence | None] = Field(default_factory=dict)
    confidence_caps: list[dict[str, Any]] = Field(default_factory=list)
    confidence_reasons: list[str] = Field(default_factory=list)
    statistics_sources: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    trend: dict[str, Any] | None = None
    opportunity: dict[str, Any] | None = None
    video_samples: list[dict[str, Any]] = Field(default_factory=list)
    channel_samples: list[dict[str, Any]] = Field(default_factory=list)
    historical_metadata: list[dict[str, Any]] = Field(default_factory=list)
    historical_statistics: list[dict[str, Any]] = Field(default_factory=list)
    analytics_metrics: list[dict[str, Any]] = Field(default_factory=list)
    independent_channels: list[dict[str, Any]] = Field(default_factory=list)
    data_freshness: dict[str, Any] = Field(default_factory=dict)
    data_completeness: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_timestamps_and_ids(self) -> EvidenceBundle:
        if self.calculated_at < self.as_of:
            raise ValueError("calculated_at must not be earlier than as_of")
        evidence_ids = [item.evidence_id for item in self.evidence]
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("evidence_id values must be unique")
        return self


class Claim(Contract):
    claim_id: str = Field(min_length=1)
    claim_type: Literal[
        "observed_fact", "statistical_pattern", "hypothesis", "recommendation"
    ]
    claim_kind: str | None = None
    statement: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    bindings: list[dict[str, Any]] = Field(default_factory=list)
    grounding_status: Literal[
        "verified", "unverified_claim", "invalid_grounding"
    ] = "unverified_claim"
    grounding_validity: Confidence = 0.5
    confidence: Confidence | None = None
    confidence_qualitative: QualitativeConfidence | None = None
    limitations: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_grounding(self) -> Claim:
        expected = GROUNDING_VALIDITY_BY_STATUS[self.grounding_status]
        if abs(float(self.grounding_validity) - expected) > 1e-9:
            raise ValueError(
                f"grounding_status={self.grounding_status} requires "
                f"grounding_validity={expected}"
            )
        return self


class StatisticalPattern(Claim):
    claim_type: Literal["statistical_pattern"] = "statistical_pattern"
    pattern_id: str = Field(min_length=1)
    feature: Literal[
        "format", "duration_bucket", "title_angle", "cadence", "language", "category"
    ]
    description: str = Field(min_length=1)
    status: Literal["confirmed", "insufficient_data"] = "confirmed"
    n: NonNegativeInt
    k: NonNegativeInt
    supporting_channels: NonNegativeInt
    supporting_channel_ids: list[str] = Field(default_factory=list)
    supporting_video_ids: list[str] = Field(default_factory=list)
    group_rate: Confidence | None = None
    baseline_rate: Confidence | None = None
    lift: NonNegativeFloat | None = None
    pattern_support: Confidence | None = None
    reasons: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_pattern(self) -> StatisticalPattern:
        if self.k > self.n:
            raise ValueError("pattern k must not exceed n")
        if self.status == "confirmed":
            if self.n < 5:
                raise ValueError("confirmed pattern requires n >= 5")
            if self.supporting_channels < 2:
                raise ValueError("confirmed pattern requires supporting_channels >= 2")
            if self.pattern_support is None:
                raise ValueError("confirmed pattern requires pattern_support")
        elif self.pattern_support is not None:
            raise ValueError("insufficient_data pattern must have pattern_support=NULL")
        return self


class Hypothesis(Claim):
    claim_type: Literal["hypothesis"] = "hypothesis"
    pattern_ids: list[str] = Field(default_factory=list)
    hypothesis_confidence: Confidence | None = None
    alternative_explanations: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_hypothesis(self) -> Hypothesis:
        if self.grounding_status == "verified":
            raise ValueError(
                "hypothesis cannot be marked verified; hypotheses remain unverified explanations"
            )
        return self


class Recommendation(Claim):
    claim_type: Literal["recommendation"] = "recommendation"
    rationale: str | None = None


class GeneratedConceptRef(Contract):
    concept_key: str = Field(min_length=1)
    concept_key_version: str = Field(default="concept-key-v1", min_length=1)
    concept_language: str = Field(min_length=2)
    priority_snapshot: dict[str, Any] = Field(default_factory=dict)
    similarity_warning_snapshot: dict[str, Any] = Field(default_factory=dict)


class UnverifiableAttribute(Contract):
    attribute: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class AudienceHypothesis(Contract):
    segment: str | None = None
    need: str | None = None
    viewing_context: str | None = None
    status: Literal["llm_hypothesis_not_measured"] = "llm_hypothesis_not_measured"


class EstimatedDuration(Contract):
    min_seconds: NonNegativeInt | None = None
    max_seconds: NonNegativeInt | None = None
    basis: str | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> EstimatedDuration:
        if (
            self.min_seconds is not None
            and self.max_seconds is not None
            and self.min_seconds > self.max_seconds
        ):
            raise ValueError("estimated_duration min_seconds must not exceed max_seconds")
        return self


class ProductionMethod(Contract):
    status: Literal["unknown", "hypothesis"] = "unknown"
    description: str | None = None
    confidence: Confidence | None = None
    limitations: list[str] = Field(default_factory=list)


class DifferentiationAxis(Contract):
    axis: Literal["audience", "format", "mechanic", "perspective", "constraints"]
    description: str = Field(min_length=1)
    contrast_ref: str | None = None
    axis_hash: str | None = None
    validation: Literal["unreviewed", "valid", "invalid_ref"] = "unreviewed"
    confirmed: bool = False


class ObservablePatternLink(Contract):
    element: Literal["format", "duration", "title_angle", "cadence"]
    pattern_id: str = Field(min_length=1)
    role: Literal["primary", "secondary", "supporting"] = "supporting"
    validation: Literal["valid", "invalid_ref", "insufficient_pattern"] = "valid"


class UnverifiablePatternElement(Contract):
    element: Literal["audience", "mechanic", "language", "category"]
    reason: Literal["unverifiable_from_metadata"] = "unverifiable_from_metadata"


class SimilarityMatch(Contract):
    source_video_id: str = Field(min_length=1)
    overlap_ratio: Confidence
    matched_ngrams: list[str] = Field(default_factory=list)


class SimilarityWarning(Contract):
    flagged: bool = False
    requires_manual_review: bool = False
    corpus_size: NonNegativeInt = 0
    corpus_hash: str | None = None
    warning_hash: str | None = None
    threshold: Confidence = 0.30
    matches: list[SimilarityMatch] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    manual_clearance: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_warning(self) -> SimilarityWarning:
        if self.flagged and not self.requires_manual_review:
            raise ValueError("flagged similarity_warning requires manual review")
        return self


class PriorityComponents(Contract):
    pattern_alignment: Score100 | None = None
    pattern_quality: Score100 | None = None
    originality_differentiation: Score100 | None = None
    audience_fit: Score100 | None = None
    evidence_quality: Score100 | None = None
    uncertainty_data_gaps: Score100 | None = None
    weights_declared: dict[str, float] = Field(
        default_factory=lambda: dict(DEFAULT_PRIORITY_WEIGHTS)
    )
    weights_used: dict[str, float] = Field(default_factory=dict)
    missing_reasons: dict[str, str] = Field(default_factory=dict)
    criterion_coverage: Confidence | None = None
    priority_score: Score100 | None = None
    priority_confidence: Confidence | None = None
    priority_qualitative_confidence: QualitativeConfidence | None = None
    priority_category: Literal[
        "test_first", "consider", "deprioritize", "insufficient_data"
    ] | None = None
    market_context: dict[str, Any] | None = None

    @field_validator("weights_declared")
    @classmethod
    def _validate_declared_weights(cls, value: dict[str, float]) -> dict[str, float]:
        if set(value) != set(DEFAULT_PRIORITY_WEIGHTS):
            raise ValueError("weights_declared must contain the six approved criteria")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in value.values()):
            raise ValueError("weights_declared values must be non-negative numbers")
        if abs(sum(float(v) for v in value.values()) - 1.0) > 1e-6:
            raise ValueError("weights_declared must sum to 1.0")
        return value

    @field_validator("weights_used")
    @classmethod
    def _validate_used_weights(cls, value: dict[str, float]) -> dict[str, float]:
        for name, weight in value.items():
            if name not in DEFAULT_PRIORITY_WEIGHTS:
                raise ValueError(f"unknown priority criterion in weights_used: {name}")
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
                raise ValueError("weights_used values must be non-negative numbers")
        if value and abs(sum(float(v) for v in value.values()) - 1.0) > 1e-6:
            raise ValueError("weights_used must sum to 1.0 when present")
        return value

    @field_validator("market_context")
    @classmethod
    def _validate_market_context(
        cls, value: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if value is None:
            return None
        unknown = sorted(set(value) - MARKET_CONTEXT_KEYS)
        if unknown:
            raise ValueError(
                "market_context may only contain Stage 5 market fields, got: "
                + ", ".join(unknown)
            )
        for forbidden in (
            "priority_score",
            "priority_category",
            "priority_confidence",
            "probability_of_success",
        ):
            if forbidden in value:
                raise ValueError(f"{forbidden} cannot be stored in market_context")
        return value

    @model_validator(mode="after")
    def _validate_priority(self) -> PriorityComponents:
        if self.audience_fit is not None:
            raise ValueError("audience_fit must be NULL in Metadata Intelligence MVP")
        for criterion in self.weights_used:
            if getattr(self, criterion) is None:
                raise ValueError(
                    f"weights_used cannot include unavailable criterion: {criterion}"
                )
        if self.weights_used and set(self.weights_used) != {
            name
            for name in (
                "pattern_alignment",
                "pattern_quality",
                "originality_differentiation",
                "audience_fit",
                "evidence_quality",
                "uncertainty_data_gaps",
            )
            if getattr(self, name) is not None
        }:
            raise ValueError("weights_used must cover exactly the available criteria")
        required_missing = [
            name for name in REQUIRED_PRIORITY_CRITERIA if getattr(self, name) is None
        ]
        if required_missing and self.priority_score is not None:
            raise ValueError(
                "priority_score must be NULL when a required criterion is missing: "
                + ", ".join(required_missing)
            )
        if required_missing and self.priority_category not in (None, "insufficient_data"):
            raise ValueError(
                "priority_category must be insufficient_data when a required criterion is missing"
            )
        if self.priority_score is None:
            if self.priority_category not in (None, "insufficient_data"):
                raise ValueError(
                    "priority_category must be insufficient_data when priority_score is NULL"
                )
        else:
            if self.priority_category is None:
                raise ValueError("priority_category is required when priority_score is set")
            expected_category = (
                "test_first"
                if self.priority_score >= 75.0
                else "consider"
                if self.priority_score >= 50.0
                else "deprioritize"
            )
            if self.priority_category != expected_category:
                raise ValueError(
                    f"priority_category must be {expected_category} for "
                    f"priority_score={self.priority_score}"
                )
        return self


class Concept(Contract):
    concept_key: str = Field(min_length=1)
    concept_key_version: str = Field(default="concept-key-v1", min_length=1)
    concept_language: str = Field(min_length=2)
    name: str = Field(min_length=1)
    target_audience: AudienceHypothesis | None = None
    format_description: str = Field(min_length=1)
    core_mechanic: str = Field(min_length=1)
    estimated_duration: EstimatedDuration | None = None
    production_method: ProductionMethod = Field(default_factory=ProductionMethod)
    differentiation: str | None = None
    differentiation_axes: list[DifferentiationAxis] = Field(default_factory=list)
    elements_from_observed_patterns: list[ObservablePatternLink] = Field(
        default_factory=list
    )
    unverifiable_pattern_elements: list[UnverifiablePatternElement] = Field(
        default_factory=list
    )
    hypothesis_elements: list[str] = Field(default_factory=list)
    supporting_evidence: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    content_dependencies: list[Literal["transcript", "visual", "audio"]] = Field(
        default_factory=list
    )
    similarity_warning: SimilarityWarning | None = None
    manual_review_status: Literal[
        "unreviewed", "needs_review", "approved", "rejected"
    ] = "unreviewed"
    manual_review_notes: str | None = None
    reviewed_at: UtcDateTime | None = None
    priority_components: PriorityComponents | None = None


class MultiSourceSource(Contract):
    pattern_id: str = Field(min_length=1)
    channel_ids_count: NonNegativeInt
    channel_set_hash: str = Field(min_length=1)


class MultiSourcePair(Contract):
    a: str = Field(min_length=1)
    b: str = Field(min_length=1)
    jaccard: Confidence
    containment: Confidence
    merged: bool
    reason: str | None = None


class MultiSourceCluster(Contract):
    cluster_id: str = Field(min_length=1)
    pattern_ids: list[str] = Field(default_factory=list)
    channel_ids_count: NonNegativeInt


class MultiSourceResult(Contract):
    thresholds: dict[str, float] = Field(
        default_factory=lambda: dict(DEFAULT_MULTI_SOURCE_THRESHOLDS)
    )
    sources: list[MultiSourceSource] = Field(default_factory=list)
    pairwise: list[MultiSourcePair] = Field(default_factory=list)
    clusters: list[MultiSourceCluster] = Field(default_factory=list)
    distinct_clusters: NonNegativeInt | None = None
    multi_source_target_clusters: Literal[5] = 5
    multi_source_synthesis: Confidence | None = None
    reason: str | None = None

    @field_validator("thresholds")
    @classmethod
    def _validate_thresholds(cls, value: dict[str, float]) -> dict[str, float]:
        if set(value) != {"same_jaccard", "same_containment"}:
            raise ValueError(
                "thresholds must contain same_jaccard and same_containment"
            )
        for name, threshold in value.items():
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
                raise ValueError(f"threshold {name} must be a number")
            expected = DEFAULT_MULTI_SOURCE_THRESHOLDS[name]
            if abs(float(threshold) - expected) > 1e-9:
                raise ValueError(
                    f"threshold {name} is fixed at {expected} by the Stage 6 contract"
                )
        return value

    @model_validator(mode="after")
    def _validate_multi_source(self) -> MultiSourceResult:
        source_ids = [source.pattern_id for source in self.sources]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("duplicate sources are not allowed")
        cluster_ids = [cluster.cluster_id for cluster in self.clusters]
        if len(cluster_ids) != len(set(cluster_ids)):
            raise ValueError("duplicate cluster_id values are not allowed")
        seen_pattern_ids: set[str] = set()
        for cluster in self.clusters:
            if not cluster.pattern_ids:
                raise ValueError("clusters must contain at least one pattern_id")
            if len(cluster.pattern_ids) != len(set(cluster.pattern_ids)):
                raise ValueError("cluster contains duplicate pattern_ids")
            overlap = seen_pattern_ids.intersection(cluster.pattern_ids)
            if overlap:
                raise ValueError(
                    "clusters must not overlap; shared patterns: "
                    + ", ".join(sorted(overlap))
                )
            seen_pattern_ids.update(cluster.pattern_ids)
        if source_ids:
            if seen_pattern_ids != set(source_ids):
                raise ValueError(
                    "clusters must partition all sources exactly once"
                )
        elif self.clusters:
            raise ValueError("clusters cannot exist without sources")

        seen_pairs: set[tuple[str, str]] = set()
        for pair in self.pairwise:
            if pair.a == pair.b:
                raise ValueError("pairwise comparison requires two distinct sources")
            key = tuple(sorted((pair.a, pair.b)))
            if key in seen_pairs:
                raise ValueError("duplicate pairwise comparison")
            seen_pairs.add(key)
            if source_ids and (pair.a not in source_ids or pair.b not in source_ids):
                raise ValueError("pairwise comparison references unknown source")

        if self.multi_source_target_clusters != DEFAULT_MULTI_SOURCE_TARGET_CLUSTERS:
            raise ValueError("multi_source_target_clusters is fixed at 5")
        if self.clusters and self.distinct_clusters is None:
            raise ValueError("distinct_clusters is required when clusters are present")
        if self.distinct_clusters is not None and self.clusters:
            if len(self.clusters) != self.distinct_clusters:
                raise ValueError("distinct_clusters must match clusters length")
        if not self.sources:
            if self.multi_source_synthesis is not None:
                raise ValueError("multi_source_synthesis must be NULL without sources")
            if self.distinct_clusters not in (None, 0):
                raise ValueError("distinct_clusters must be empty/NULL without sources")
            return self
        if self.distinct_clusters is None:
            if self.multi_source_synthesis is not None:
                raise ValueError(
                    "multi_source_synthesis must be NULL when distinct_clusters is unknown"
                )
            return self
        if self.distinct_clusters == 0:
            if self.multi_source_synthesis is not None:
                raise ValueError(
                    "multi_source_synthesis must be NULL when distinct_clusters == 0"
                )
            return self
        expected = min(
            1.0,
            max(
                0.0,
                (self.distinct_clusters - 1)
                / (DEFAULT_MULTI_SOURCE_TARGET_CLUSTERS - 1),
            ),
        )
        if self.multi_source_synthesis is None or abs(
            float(self.multi_source_synthesis) - expected
        ) > 1e-6:
            raise ValueError(
                f"multi_source_synthesis must equal {expected:.6f} for "
                f"{self.distinct_clusters} clusters and target "
                f"{DEFAULT_MULTI_SOURCE_TARGET_CLUSTERS}"
            )
        return self


class AIRequest(Contract):
    request_id: str | None = None
    task: str = Field(min_length=1)
    system_prompt: str = ""
    input_payload: dict[str, Any] = Field(default_factory=dict)
    response_schema: dict[str, Any] | None = None
    max_output_tokens: PositiveInt
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AIResponse(Contract):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    text: str = ""
    parsed: dict[str, Any] | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    usage_estimated: bool = False
    latency_ms: NonNegativeInt | None = None
    finish_reason: str | None = None
    request_hash: str = Field(min_length=1)
    response_hash: str = Field(min_length=1)
    received_at: UtcDateTime


class BudgetReservation(Contract):
    id: PositiveInt | None = None
    ai_run_id: PositiveInt | None = None
    ai_analysis_id: PositiveInt | None = None
    budget_day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    prompt_version: str | None = None
    task: str | None = None
    request_hash: str = Field(min_length=1)
    response_hash: str | None = None
    status: Literal[
        "reserved",
        "expired_consumed",
        "completed",
        "failed",
        "rate_limited",
        "invalid_response",
    ] = "reserved"
    reserved_at: UtcDateTime
    expires_at: UtcDateTime
    finished_at: UtcDateTime | None = None
    reserved_requests: PositiveInt = 1
    reserved_input_tokens: NonNegativeInt = 0
    reserved_output_tokens: NonNegativeInt = 0
    reserved_cost: Money = None
    actual_requests: NonNegativeInt | None = None
    actual_input_tokens: NonNegativeInt | None = None
    actual_output_tokens: NonNegativeInt | None = None
    actual_cost: Money = None
    usage_estimated: bool = False
    input_bound_mode: Literal["provider_tokenizer", "byte_upper_bound"] = (
        "byte_upper_bound"
    )
    strict_token_bound: bool = False
    outcome_unknown: bool = False
    outcome_was_unknown: bool = False
    reconciliation_pending: bool = False
    late_response_received: bool = False
    reconciled_at: UtcDateTime | None = None
    unknown_reason: str | None = None
    terminal_reason: str | None = None
    reservation_overrun: bool = False
    overrun_input_tokens: NonNegativeInt = 0
    overrun_output_tokens: NonNegativeInt = 0
    overrun_cost: Money = None
    budget_limit_exceeded: bool = False
    duplicate_late_response_count: NonNegativeInt = 0
    reported_usage: dict[str, Any] | None = None
    http_status: NonNegativeInt | None = None
    finish_reason: str | None = None
    duration_ms: NonNegativeInt | None = None
    error_sanitized: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: UtcDateTime | None = None

    @model_validator(mode="after")
    def _validate_state(self) -> BudgetReservation:
        if self.expires_at < self.reserved_at:
            raise ValueError("expires_at must not be earlier than reserved_at")
        if self.finished_at is not None and self.finished_at < self.reserved_at:
            raise ValueError("finished_at must not be earlier than reserved_at")
        if self.reconciled_at is not None and self.reconciled_at < self.reserved_at:
            raise ValueError("reconciled_at must not be earlier than reserved_at")

        has_any_overrun = (
            self.overrun_input_tokens > 0
            or self.overrun_output_tokens > 0
            or (self.overrun_cost is not None and self.overrun_cost > 0)
        )
        has_any_actual = any(
            value is not None
            for value in (
                self.actual_requests,
                self.actual_input_tokens,
                self.actual_output_tokens,
                self.actual_cost,
            )
        )

        if self.status == "reserved":
            if self.reconciliation_pending or self.outcome_unknown or self.outcome_was_unknown:
                raise ValueError("reserved entry cannot be pending/unknown")
            if self.late_response_received or self.reconciled_at is not None:
                raise ValueError("reserved entry cannot contain late response/reconciliation data")
            if self.finished_at is not None:
                raise ValueError("reserved entry cannot have finished_at")
            if has_any_actual:
                raise ValueError("reserved entry cannot contain actual usage values")
            if self.reservation_overrun or has_any_overrun:
                raise ValueError("reserved entry cannot contain overrun data")
            if self.terminal_reason is not None or self.unknown_reason is not None:
                raise ValueError("reserved entry cannot have terminal/unknown reason")
            if self.duplicate_late_response_count != 0:
                raise ValueError("reserved entry cannot have duplicate late response count")
        elif self.status == "expired_consumed":
            if not self.reconciliation_pending or not self.outcome_unknown:
                raise ValueError(
                    "expired_consumed requires reconciliation_pending=true and "
                    "outcome_unknown=true"
                )
            if self.actual_requests != self.reserved_requests:
                raise ValueError("expired_consumed must count reserved requests as actual")
            if self.actual_input_tokens != self.reserved_input_tokens:
                raise ValueError("expired_consumed must count reserved input tokens as actual")
            if self.actual_output_tokens != self.reserved_output_tokens:
                raise ValueError("expired_consumed must count reserved output tokens as actual")
            if self.actual_cost != self.reserved_cost:
                raise ValueError("expired_consumed must count reserved cost as actual")
            if self.late_response_received or self.reconciled_at is not None:
                raise ValueError(
                    "expired_consumed cannot already contain a reconciled late response"
                )
            if self.reservation_overrun or has_any_overrun:
                raise ValueError("expired_consumed cannot contain overrun data")
        else:
            if self.reconciliation_pending or self.outcome_unknown:
                raise ValueError(
                    "terminal entry cannot be reconciliation_pending/outcome_unknown"
                )
            if self.actual_requests is None or self.actual_input_tokens is None:
                raise ValueError("terminal entry requires actual usage values")
            if self.actual_output_tokens is None:
                raise ValueError("terminal entry requires actual output tokens")
            if self.late_response_received:
                if not self.outcome_was_unknown:
                    raise ValueError(
                        "late_response_received requires outcome_was_unknown=true"
                    )
                if self.reconciled_at is None:
                    raise ValueError(
                        "late_response_received requires reconciled_at"
                    )
            if self.reconciled_at is not None:
                if not self.late_response_received or not self.outcome_was_unknown:
                    raise ValueError(
                        "reconciled_at requires late_response_received=true and "
                        "outcome_was_unknown=true"
                    )
            if self.outcome_was_unknown and not self.late_response_received:
                raise ValueError(
                    "terminal outcome_was_unknown requires late_response_received=true"
                )

        # actual_* must never be lower than the reservation it settles, and must
        # never be contradictory about presence of money values.
        for field_name in ("actual_input_tokens", "actual_output_tokens"):
            actual = getattr(self, field_name)
            reserved = getattr(self, field_name.replace("actual_", "reserved_"))
            if actual is not None and actual < reserved:
                raise ValueError(f"{field_name} must be >= reserved value")
        if self.actual_requests is not None and self.actual_requests < self.reserved_requests:
            raise ValueError("actual_requests must be >= reserved_requests")
        if self.actual_requests is None and self.status != "reserved":
            raise ValueError("settled budget entry requires actual_requests")
        if (self.reserved_cost is None) != (self.actual_cost is None):
            if self.status != "reserved":
                raise ValueError(
                    "actual_cost and reserved_cost must both be set or both be NULL"
                )
        if self.actual_cost is not None and self.reserved_cost is not None:
            if self.actual_cost < self.reserved_cost:
                raise ValueError("actual_cost must be >= reserved_cost")

        token_diff_input = (
            self.actual_input_tokens - self.reserved_input_tokens
            if self.actual_input_tokens is not None
            else 0
        )
        token_diff_output = (
            self.actual_output_tokens - self.reserved_output_tokens
            if self.actual_output_tokens is not None
            else 0
        )
        if self.reserved_cost is not None and self.actual_cost is not None:
            cost_diff = self.actual_cost - self.reserved_cost
        elif self.reserved_cost is None and self.actual_cost is None:
            cost_diff = Decimal("0")
        else:
            cost_diff = Decimal("0")

        expected_any_diff = (
            token_diff_input > 0
            or token_diff_output > 0
            or cost_diff > 0
        )
        if self.reservation_overrun:
            if not expected_any_diff:
                raise ValueError("reservation_overrun requires positive overrun values")
            if self.overrun_input_tokens != token_diff_input:
                raise ValueError(
                    "overrun_input_tokens must equal actual_input_tokens - reserved_input_tokens"
                )
            if self.overrun_output_tokens != token_diff_output:
                raise ValueError(
                    "overrun_output_tokens must equal actual_output_tokens - reserved_output_tokens"
                )
            if self.reserved_cost is None and self.actual_cost is None:
                if self.overrun_cost not in (None, Decimal("0")):
                    raise ValueError("overrun_cost must be NULL/0 when no prices are configured")
            elif self.overrun_cost != cost_diff:
                raise ValueError("overrun_cost must equal actual_cost - reserved_cost")
        else:
            if has_any_overrun:
                raise ValueError("overrun fields must be zero/NULL without reservation_overrun")
            if expected_any_diff:
                raise ValueError(
                    "actual usage exceeds reserved values; reservation_overrun must be true"
                )
        return self


class BudgetUsage(Contract):
    budget_day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    requests_used: NonNegativeInt = 0
    input_tokens_used: NonNegativeInt = 0
    output_tokens_used: NonNegativeInt = 0
    cost_used: Money = None
    cost_currency: str | None = None
    active_reserved_entries: NonNegativeInt = 0
    expired_consumed_entries: NonNegativeInt = 0
    terminal_entries: NonNegativeInt = 0
    unknown_cost_entries: NonNegativeInt = 0
    cost_status: str | None = None
    computed_at: UtcDateTime | None = None


class GroundingConfidence(Contract):
    value: Confidence | None = None
    qualitative: QualitativeConfidence | None = None
    total_claims: NonNegativeInt = 0
    verified_claims: NonNegativeInt = 0
    unverified_claims: NonNegativeInt = 0
    invalid_claims: NonNegativeInt = 0

    @model_validator(mode="after")
    def _validate_counts(self) -> GroundingConfidence:
        total = (
            self.verified_claims + self.unverified_claims + self.invalid_claims
        )
        if total != self.total_claims:
            raise ValueError(
                "verified + unverified + invalid claims must equal total_claims"
            )
        return self


class ConfidenceSummary(Contract):
    """Typed confidence block; rejects arbitrary dictionaries bypassing bounds."""

    value: Confidence | None = None
    qualitative: QualitativeConfidence | None = None
    components: dict[str, Confidence | None] = Field(default_factory=dict)
    weights: dict[str, float] = Field(default_factory=dict)
    caps: list[dict[str, Any]] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    source: str | None = None
    n: NonNegativeInt | None = None
    available_weight: Confidence | None = None

    @field_validator("weights")
    @classmethod
    def _validate_weights(cls, value: dict[str, float]) -> dict[str, float]:
        for name, weight in value.items():
            if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                raise ValueError(f"weight {name} must be a number")
            if not 0.0 <= float(weight) <= 1.0:
                raise ValueError(f"weight {name} must be in [0, 1]")
        return value


class HypothesisConfidenceRecord(Contract):
    claim_id: str | None = None
    value: Confidence | None = None
    qualitative: QualitativeConfidence | None = None
    components: dict[str, Confidence | None] = Field(default_factory=dict)
    weights: dict[str, float] = Field(default_factory=dict)
    caps: list[dict[str, Any]] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class AnalysisConfidence(Contract):
    evidence_confidence: ConfidenceSummary = Field(default_factory=ConfidenceSummary)
    pattern_support: ConfidenceSummary = Field(default_factory=ConfidenceSummary)
    grounding_validity: GroundingConfidence = Field(
        default_factory=GroundingConfidence
    )
    hypothesis_confidence: list[HypothesisConfidenceRecord] = Field(default_factory=list)
    summary_qualitative: QualitativeConfidence = "low"


_SPECIALIZED_CLAIM_FIELDS: dict[str, tuple[str, ...]] = {
    "statistical_pattern": (
        "pattern_id",
        "feature",
        "description",
        "status",
        "n",
        "k",
        "supporting_channels",
        "supporting_channel_ids",
        "supporting_video_ids",
        "group_rate",
        "baseline_rate",
        "lift",
        "pattern_support",
        "reasons",
    ),
    "hypothesis": (
        "pattern_ids",
        "hypothesis_confidence",
        "alternative_explanations",
    ),
    "recommendation": ("rationale",),
}


def _coerce_claim_value(value: object) -> object:
    if isinstance(value, Claim):
        return value
    if not isinstance(value, dict):
        return value
    claim_type = value.get("claim_type")
    if claim_type == "statistical_pattern":
        if any(field in value for field in _SPECIALIZED_CLAIM_FIELDS["statistical_pattern"]):
            return StatisticalPattern.model_validate(value)
        return Claim.model_validate(value)
    if claim_type == "hypothesis":
        if any(field in value for field in _SPECIALIZED_CLAIM_FIELDS["hypothesis"]):
            return Hypothesis.model_validate(value)
        return Claim.model_validate(value)
    if claim_type == "recommendation":
        if any(field in value for field in _SPECIALIZED_CLAIM_FIELDS["recommendation"]):
            return Recommendation.model_validate(value)
        return Claim.model_validate(value)
    return Claim.model_validate(value)


class AnalysisResult(Contract):
    analysis_id: str = Field(min_length=1)
    analysis_type: Literal[
        "trend_explanation",
        "format_analysis",
        "channel_analysis",
        "video_analysis",
        "opportunity_portfolio",
        "concept_set",
    ]
    schema_version: str = Field(min_length=1)
    target: AnalysisTarget
    as_of: UtcDateTime
    calculated_at: UtcDateTime
    languages: dict[str, str] = Field(default_factory=dict)
    status: Literal["completed", "partial", "insufficient_data", "failed"]
    summary: str = Field(min_length=1)
    claims: list[Claim] = Field(default_factory=list)
    observed_facts: list[Claim] = Field(default_factory=list)
    statistical_patterns: list[StatisticalPattern] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    recommendations: list[Recommendation] = Field(default_factory=list)
    unverifiable_attributes: list[UnverifiableAttribute] = Field(default_factory=list)
    generated_concepts: list[GeneratedConceptRef] = Field(default_factory=list)
    confidence: AnalysisConfidence = Field(default_factory=AnalysisConfidence)
    validation: dict[str, Any] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)
    evidence: list[EvidenceReference] = Field(default_factory=list)
    evidence_fingerprint: str = Field(min_length=1)
    provenance: dict[str, Any] = Field(default_factory=dict)
    model_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: UtcDateTime

    @field_validator("claims", mode="before")
    @classmethod
    def _coerce_claims(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, (str, bytes)) or not isinstance(value, list):
            return value
        return [_coerce_claim_value(item) for item in value]

    @field_serializer(
        "claims",
        "observed_facts",
        "statistical_patterns",
        "hypotheses",
        "recommendations",
        mode="plain",
    )
    def _serialize_claims(self, value: list[Claim]) -> list[dict[str, Any]]:
        return [item.model_dump() for item in value]

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        # The Analyst result is an interchange contract; default to JSON-safe
        # primitive datetimes so model_dump -> JSON -> model_validate works
        # directly. Explicit mode="python" remains available when requested.
        if not args and "mode" not in kwargs:
            kwargs["mode"] = "json"
        return super().model_dump(*args, **kwargs)

    @model_validator(mode="after")
    def _validate_result(self) -> AnalysisResult:
        if self.calculated_at < self.as_of:
            raise ValueError("calculated_at must not be earlier than as_of")
        if self.created_at < self.as_of:
            raise ValueError("created_at must not be earlier than as_of")

        claim_ids = [claim.claim_id for claim in self.claims]
        if len(claim_ids) != len(set(claim_ids)):
            raise ValueError("claim_id values must be unique")
        claims_by_id = {claim.claim_id: claim for claim in self.claims}

        def projection_matches(source: Claim, projected: Claim) -> bool:
            base_match = (
                source.claim_type == projected.claim_type
                and source.statement == projected.statement
                and source.evidence_ids == projected.evidence_ids
                and source.bindings == projected.bindings
                and source.confidence == projected.confidence
                and source.limitations == projected.limitations
                and source.grounding_status == projected.grounding_status
            )
            if not base_match:
                return False
            if type(source) is not Claim and type(projected) is not Claim:
                return source.model_dump() == projected.model_dump()
            return True

        def validate_projection(
            projections: list[Claim],
            *,
            expected_type: str,
            label: str,
        ) -> None:
            seen_ids: set[str] = set()
            for claim in projections:
                if claim.claim_type != expected_type:
                    raise ValueError(
                        f"{label} must contain only {expected_type} claims"
                    )
                if claim.grounding_status == "invalid_grounding":
                    raise ValueError(
                        f"{label} cannot contain invalid_grounding claims"
                    )
                if claim.claim_id in seen_ids:
                    raise ValueError(
                        f"{label} contains duplicate claim_id {claim.claim_id}"
                    )
                seen_ids.add(claim.claim_id)
                source = claims_by_id.get(claim.claim_id)
                if source is None:
                    raise ValueError(
                        f"{label} claim {claim.claim_id} must exist in claims"
                    )
                if source.claim_type != expected_type:
                    raise ValueError(
                        f"{label} claim {claim.claim_id} type does not match claims"
                    )
                if not projection_matches(source, claim):
                    raise ValueError(
                        f"{label} claim {claim.claim_id} content differs from claims"
                    )

        validate_projection(
            self.observed_facts,
            expected_type="observed_fact",
            label="observed_facts",
        )
        validate_projection(
            list(self.statistical_patterns),
            expected_type="statistical_pattern",
            label="statistical_patterns",
        )
        validate_projection(
            list(self.hypotheses),
            expected_type="hypothesis",
            label="hypotheses",
        )
        validate_projection(
            list(self.recommendations),
            expected_type="recommendation",
            label="recommendations",
        )

        grounding = self.confidence.grounding_validity
        if not self.claims:
            if grounding.total_claims != 0 or grounding.value is not None:
                raise ValueError(
                    "grounding_validity must be NULL with zero counts when claims is empty"
                )
            if self.confidence.summary_qualitative == "high":
                raise ValueError(
                    "summary_qualitative cannot be high when there are no claims"
                )
        else:
            if grounding.total_claims != len(self.claims):
                raise ValueError(
                    "confidence.grounding_validity.total_claims must equal len(claims)"
                )
            verified = sum(
                1 for claim in self.claims if claim.grounding_status == "verified"
            )
            unverified = sum(
                1
                for claim in self.claims
                if claim.grounding_status == "unverified_claim"
            )
            invalid = sum(
                1
                for claim in self.claims
                if claim.grounding_status == "invalid_grounding"
            )
            if (
                grounding.verified_claims != verified
                or grounding.unverified_claims != unverified
                or grounding.invalid_claims != invalid
            ):
                raise ValueError(
                    "confidence.grounding_validity claim counts must match claims"
                )
            expected_mean = sum(
                float(claim.grounding_validity) for claim in self.claims
            ) / len(self.claims)
            if grounding.value is None or abs(
                float(grounding.value) - expected_mean
            ) > 1e-6:
                raise ValueError(
                    "confidence.grounding_validity.value must equal mean over all claims"
                )

        grounding_validation = self.validation.get("grounding")
        if isinstance(grounding_validation, dict):
            rejected = grounding_validation.get("rejected_claims") or []
            if isinstance(rejected, list):
                for item in rejected:
                    if not isinstance(item, dict):
                        continue
                    claim_id = item.get("claim_id")
                    if claim_id is None:
                        continue
                    target_claim = claims_by_id.get(str(claim_id))
                    if target_claim is None:
                        raise ValueError(
                            "rejected_claims must reference claim_id present in claims"
                        )
                    if target_claim.grounding_status != "invalid_grounding":
                        raise ValueError(
                            "rejected_claims must reference invalid_grounding claims"
                        )
        return self
