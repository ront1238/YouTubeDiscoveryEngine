from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from discovery.ai.contracts import (
    AnalysisConfidence,
    AnalysisResult,
    ConfidenceSummary,
    EvidenceBundle,
    GroundingConfidence,
    Hypothesis,
    HypothesisConfidenceRecord,
    QualitativeConfidence,
)

PATTERN_SUPPORT_WEIGHTS: dict[str, float] = {
    "prevalence": 0.25,
    "sample_adequacy": 0.30,
    "channel_diversity": 0.25,
    "effect_strength": 0.20,
}
EVIDENCE_CONFIDENCE_WEIGHTS: dict[str, float] = {
    "mean_data_confidence": 0.30,
    "metric_coverage": 0.20,
    "metadata_completeness": 0.20,
    "sample_coverage": 0.15,
    "freshness": 0.15,
}
HYPOTHESIS_CONFIDENCE_WEIGHTS: dict[str, float] = {
    "evidence_confidence": 0.40,
    "pattern_support": 0.35,
    "grounding_validity": 0.25,
}
PRIORITY_CONFIDENCE_WEIGHTS: dict[str, float] = {
    "evidence_confidence": 0.30,
    "pattern_support_avg": 0.25,
    "grounding_validity": 0.25,
    "criterion_coverage": 0.20,
}
PATTERN_MIN_SAMPLE = 5
PATTERN_MIN_CHANNELS = 2


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def qualitative_from_value(value: float | None) -> QualitativeConfidence | None:
    if value is None:
        return None
    if value >= 0.75:
        return "high"
    if value >= 0.50:
        return "medium"
    return "low"


@dataclass(frozen=True, slots=True)
class ConfidenceResult:
    value: float | None
    qualitative: QualitativeConfidence | None
    components: dict[str, float | None] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)
    caps: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    source: str | None = None
    available_weight: float | None = None

    def to_summary(self) -> ConfidenceSummary:
        return ConfidenceSummary(
            value=self.value,
            qualitative=self.qualitative,
            components=self.components,
            weights=self.weights,
            caps=self.caps,
            reasons=self.reasons,
            source=self.source,
            available_weight=self.available_weight,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "qualitative": self.qualitative,
            "components": dict(self.components),
            "weights": dict(self.weights),
            "caps": list(self.caps),
            "reasons": list(self.reasons),
            "source": self.source,
            "available_weight": self.available_weight,
        }


@dataclass(frozen=True, slots=True)
class PatternSupportResult:
    value: float | None
    status: str
    components: dict[str, float | None]
    weights: dict[str, float]
    reasons: list[str]
    n: int
    k: int
    supporting_channels: int

    @property
    def insufficient(self) -> bool:
        return self.status != "confirmed"

    def to_summary(self) -> ConfidenceSummary:
        return ConfidenceSummary(
            value=self.value,
            qualitative=qualitative_from_value(self.value),
            components=self.components,
            weights=self.weights,
            reasons=self.reasons,
            source="pattern_support",
            n=self.n,
            available_weight=sum(
                self.weights.get(name, 0.0)
                for name, value in self.components.items()
                if value is not None
            ),
        )


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _weighted_available(
    components: dict[str, float | None], declared: dict[str, float]
) -> tuple[float | None, dict[str, float], float | None]:
    available = {
        name: value
        for name, value in components.items()
        if value is not None and name in declared and declared[name] > 0
    }
    available_weight = sum(declared[name] for name in available)
    if available_weight <= 0:
        return None, {}, None
    weights = {
        name: declared[name] / available_weight for name in available
    }
    score = sum(weights[name] * float(available[name]) for name in available)
    return clamp(score), weights, available_weight


def compute_pattern_support(
    n: int,
    k: int,
    supporting_channels: int,
    *,
    effect_strength: float | None = None,
    lift: float | None = None,
    min_sample: int = PATTERN_MIN_SAMPLE,
    min_channels: int = PATTERN_MIN_CHANNELS,
) -> PatternSupportResult:
    """Compute Pattern Support with explicit insufficient-data handling.

    ``effect_strength`` is an optional normalized [0, 1] component. When it is
    absent it is excluded with weight normalization (never treated as zero).
    For confirmed patterns the Stage 6 gates require n >= 5, at least two
    supporting channels and a non-NULL pattern support value.
    """

    for name, value in (("n", n), ("k", k), ("supporting_channels", supporting_channels)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    reasons: list[str] = []
    components: dict[str, float | None] = {
        "prevalence": None,
        "sample_adequacy": None,
        "channel_diversity": None,
        "effect_strength": None,
    }
    if n <= 0:
        reasons.append("no_samples")
    if k > n:
        raise ValueError("k must not exceed n")
    if n < min_sample:
        reasons.append("insufficient_sample_size")
    if supporting_channels < min_channels:
        reasons.append("insufficient_supporting_channels")
    if reasons:
        return PatternSupportResult(
            value=None,
            status="insufficient_data",
            components=components,
            weights={},
            reasons=reasons,
            n=n,
            k=k,
            supporting_channels=supporting_channels,
        )

    components["prevalence"] = clamp(k / n)
    components["sample_adequacy"] = clamp(n / (n + 10.0))
    components["channel_diversity"] = clamp(supporting_channels / 3.0)
    resolved_effect = _number(effect_strength)
    if resolved_effect is None and lift is not None:
        lift_number = _number(lift)
        if lift_number is not None:
            resolved_effect = clamp((lift_number - 1.0) / 2.0)
    if resolved_effect is not None:
        components["effect_strength"] = clamp(resolved_effect)
    value, weights, available_weight = _weighted_available(
        components, PATTERN_SUPPORT_WEIGHTS
    )
    if value is None or available_weight is None:
        return PatternSupportResult(
            value=None,
            status="insufficient_data",
            components=components,
            weights={},
            reasons=["no_available_components"],
            n=n,
            k=k,
            supporting_channels=supporting_channels,
        )
    return PatternSupportResult(
        value=value,
        status="confirmed",
        components=components,
        weights=weights,
        reasons=[],
        n=n,
        k=k,
        supporting_channels=supporting_channels,
    )


def compute_evidence_confidence(
    bundle: EvidenceBundle | None = None,
    *,
    opportunity_evidence_confidence: float | None = None,
    video_samples: list[dict[str, Any]] | None = None,
    video_snapshot_count: int | None = None,
    latest_video_snapshot_at: object = None,
) -> ConfidenceResult:
    """Compute Evidence Confidence.

    If Stage 5 Opportunity Evidence Confidence is available it is reused
    unchanged. Otherwise a fallback deterministic score is computed from mean
    VideoMetric.data_confidence, metric coverage, metadata completeness,
    sample coverage and freshness with caps.
    """

    opportunity_value = _number(opportunity_evidence_confidence)
    if opportunity_value is None and bundle is not None and isinstance(bundle.opportunity, dict):
        opportunity_value = _number(bundle.opportunity.get("evidence_confidence"))
    if opportunity_value is not None:
        # Stage 5 stores Opportunity Evidence Confidence on a 0-100 scale while
        # Stage 6 Evidence Confidence is normalized to 0-1.
        if opportunity_value > 1.0:
            opportunity_value = opportunity_value / 100.0
        opportunity_value = clamp(opportunity_value)
        return ConfidenceResult(
            value=opportunity_value,
            qualitative=qualitative_from_value(opportunity_value),
            components={"opportunity_evidence_confidence": opportunity_value},
            weights={"opportunity_evidence_confidence": 1.0},
            caps=[],
            reasons=["reused_stage5_opportunity_evidence_confidence"],
            source="opportunity_evidence_confidence",
            available_weight=1.0,
        )

    samples = list(video_samples if video_samples is not None else (bundle.video_samples if bundle else []))
    if not samples:
        return ConfidenceResult(
            value=None,
            qualitative=None,
            components={name: None for name in EVIDENCE_CONFIDENCE_WEIGHTS},
            weights={},
            caps=[],
            reasons=["no_video_samples"],
            source="fallback_components",
            available_weight=None,
        )

    data_confidences = [
        value
        for value in (_number(sample.get("data_confidence")) for sample in samples)
        if value is not None
    ]
    mean_data_confidence = (
        clamp(sum(clamp(value) for value in data_confidences) / len(data_confidences))
        if data_confidences
        else None
    )

    metric_present = 0
    for sample in samples:
        if sample.get("analytics_metric_available") is True or sample.get("data_confidence") is not None:
            metric_present += 1
    metric_coverage = clamp(metric_present / len(samples))

    metadata_fields = (
        "title",
        "format_known",
        "duration_seconds",
        "language_known",
        "category_id",
    )
    filled = 0
    total = 0
    for sample in samples:
        for field_name in metadata_fields:
            total += 1
            if field_name == "format_known":
                if sample.get("format") not in (None, "", "unknown"):
                    filled += 1
            elif field_name == "language_known":
                if sample.get("language"):
                    filled += 1
            elif sample.get(field_name) not in (None, ""):
                filled += 1
    metadata_completeness = clamp(filled / total) if total else None
    sample_coverage = clamp(len(samples) / 5.0)

    freshness_value: float | None = None
    freshness_reasons: list[str] = []
    latest_at = latest_video_snapshot_at
    if latest_at is None and bundle is not None:
        freshness = bundle.data_freshness.get("video_snapshots") if isinstance(bundle.data_freshness, dict) else None
        if isinstance(freshness, dict):
            age_hours = _number(freshness.get("age_hours"))
            if age_hours is not None:
                freshness_value = clamp(1.0 - max(0.0, age_hours) / (24.0 * 30.0))
                if age_hours <= 24.0:
                    freshness_value = 1.0
                freshness_reasons.append(f"latest_snapshot_age_hours={age_hours:.2f}")
    if freshness_value is None:
        snapshots = video_snapshot_count
        if snapshots is None and bundle is not None:
            snapshots = len(bundle.video_snapshot_ids)
        if snapshots:
            freshness_value = 0.5
            freshness_reasons.append("freshness_unavailable_conservative_half")
        else:
            freshness_value = None
            freshness_reasons.append("no_video_snapshots_for_freshness")

    components: dict[str, float | None] = {
        "mean_data_confidence": mean_data_confidence,
        "metric_coverage": metric_coverage,
        "metadata_completeness": metadata_completeness,
        "sample_coverage": sample_coverage,
        "freshness": freshness_value,
    }
    value, weights, available_weight = _weighted_available(
        components, EVIDENCE_CONFIDENCE_WEIGHTS
    )
    reasons: list[str] = list(freshness_reasons)
    caps: list[dict[str, Any]] = []

    def apply_cap(cap_value: float, reason: str) -> None:
        nonlocal value
        caps.append({"cap": cap_value, "reason": reason})
        if value is None or value > cap_value:
            value = cap_value
        reasons.append(reason)

    unique_channels = {
        str(sample.get("channel_id"))
        for sample in samples
        if sample.get("channel_id")
    }
    if bundle is not None:
        latest_video_snapshot_at = latest_video_snapshot_at
    if not bundle or not bundle.video_snapshot_ids:
        apply_cap(0.10, "cap_no_observations")
    if len(samples) < 5:
        apply_cap(0.50, "cap_limited_sample")
    if metadata_completeness is not None and metadata_completeness < 0.5:
        apply_cap(0.40, "cap_missing_metadata")
    if len(unique_channels) < 2:
        apply_cap(0.35, "cap_few_independent_channels")
    if bundle is not None and "video_snapshots" in bundle.data_freshness:
        video_freshness = bundle.data_freshness.get("video_snapshots")
        age = _number(
            video_freshness.get("age_hours")
            if isinstance(video_freshness, dict)
            else None
        )
        if age is not None and age > 24.0 * 7:
            apply_cap(0.45, "cap_stale_snapshots")
    if value is None:
        return ConfidenceResult(
            value=None,
            qualitative=None,
            components=components,
            weights=weights,
            caps=caps,
            reasons=reasons + ["no_available_confidence_components"],
            source="fallback_components",
            available_weight=available_weight,
        )
    return ConfidenceResult(
        value=clamp(value),
        qualitative=qualitative_from_value(clamp(value)),
        components=components,
        weights=weights,
        caps=caps,
        reasons=reasons,
        source="fallback_components",
        available_weight=available_weight,
    )


def _claim_status(claim: Any) -> str | None:
    if isinstance(claim, str):
        return claim
    if isinstance(claim, dict):
        return claim.get("grounding_status")
    return getattr(claim, "grounding_status", None)


def compute_grounding_validity(claims: list[Any]) -> float | None:
    if not claims:
        return None
    total = 0.0
    for claim in claims:
        status = _claim_status(claim)
        if status == "verified":
            total += 1.0
        elif status == "unverified_claim":
            total += 0.5
        else:
            total += 0.0
    return total / len(claims)


def build_grounding_confidence(claims: list[Any]) -> GroundingConfidence:
    if not claims:
        return GroundingConfidence(value=None, qualitative=None, total_claims=0)
    verified = sum(1 for c in claims if _claim_status(c) == "verified")
    unverified = sum(
        1 for c in claims if _claim_status(c) == "unverified_claim"
    )
    invalid = sum(
        1 for c in claims if _claim_status(c) not in {"verified", "unverified_claim"}
    )
    value = compute_grounding_validity(claims)
    return GroundingConfidence(
        value=value,
        qualitative=qualitative_from_value(value),
        total_claims=len(claims),
        verified_claims=verified,
        unverified_claims=unverified,
        invalid_claims=invalid,
    )


def compute_hypothesis_confidence(
    evidence_confidence: float | None,
    pattern_support: float | None,
    grounding_validity: float | None,
    *,
    pattern_available: bool | None = None,
) -> ConfidenceResult:
    if pattern_available is False:
        pattern_support = None
    components: dict[str, float | None] = {
        "evidence_confidence": clamp(evidence_confidence)
        if _number(evidence_confidence) is not None
        else None,
        "pattern_support": clamp(pattern_support)
        if _number(pattern_support) is not None
        else None,
        "grounding_validity": clamp(grounding_validity)
        if _number(grounding_validity) is not None
        else None,
    }
    value, weights, available_weight = _weighted_available(
        components, HYPOTHESIS_CONFIDENCE_WEIGHTS
    )
    if value is None:
        return ConfidenceResult(
            value=None,
            qualitative=None,
            components=components,
            weights=weights,
            caps=[],
            reasons=["no_available_hypothesis_components"],
            source="hypothesis_confidence",
            available_weight=available_weight,
        )
    caps: list[dict[str, Any]] = []
    reasons: list[str] = []
    if components["grounding_validity"] is not None:
        if components["grounding_validity"] <= 0.0:
            caps.append({"cap": 0.20, "reason": "cap_invalid_grounding"})
            value = min(value, 0.20)
            reasons.append("cap_invalid_grounding")
        elif components["grounding_validity"] <= 0.5:
            caps.append({"cap": 0.75, "reason": "cap_unverified_hypothesis_grounding"})
            value = min(value, 0.75)
            reasons.append("cap_unverified_hypothesis_grounding")
    if components["evidence_confidence"] is not None and components["evidence_confidence"] < 0.5:
        caps.append({"cap": 0.60, "reason": "cap_low_evidence_confidence"})
        value = min(value, 0.60)
        reasons.append("cap_low_evidence_confidence")
    if components["pattern_support"] is None:
        caps.append({"cap": 0.70, "reason": "cap_missing_pattern_support"})
        value = min(value, 0.70)
        reasons.append("cap_missing_pattern_support")
    value = clamp(value)
    return ConfidenceResult(
        value=value,
        qualitative=qualitative_from_value(value),
        components=components,
        weights=weights,
        caps=caps,
        reasons=reasons,
        source="hypothesis_confidence",
        available_weight=available_weight,
    )


def compute_priority_confidence(
    evidence_confidence: float | None,
    pattern_support_avg: float | None,
    grounding_validity: float | None,
    criterion_coverage: float | None,
) -> ConfidenceResult:
    components: dict[str, float | None] = {
        "evidence_confidence": clamp(evidence_confidence)
        if _number(evidence_confidence) is not None
        else None,
        "pattern_support_avg": clamp(pattern_support_avg)
        if _number(pattern_support_avg) is not None
        else None,
        "grounding_validity": clamp(grounding_validity)
        if _number(grounding_validity) is not None
        else None,
        "criterion_coverage": clamp(criterion_coverage)
        if _number(criterion_coverage) is not None
        else None,
    }
    value, weights, available_weight = _weighted_available(
        components, PRIORITY_CONFIDENCE_WEIGHTS
    )
    if value is None:
        return ConfidenceResult(
            value=None,
            qualitative=None,
            components=components,
            weights=weights,
            caps=[],
            reasons=["no_available_priority_confidence_components"],
            source="priority_confidence",
            available_weight=available_weight,
        )
    return ConfidenceResult(
        value=clamp(value),
        qualitative=qualitative_from_value(clamp(value)),
        components=components,
        weights=weights,
        caps=[],
        reasons=[],
        source="priority_confidence",
        available_weight=available_weight,
    )


def build_hypothesis_confidence_records(
    claims: list[Any],
    *,
    evidence_confidence: float | None,
    pattern_support_by_id: dict[str, float | None],
) -> list[HypothesisConfidenceRecord]:
    records: list[HypothesisConfidenceRecord] = []
    for claim in claims:
        if getattr(claim, "claim_type", None) != "hypothesis":
            continue
        pattern_ids = list(getattr(claim, "pattern_ids", []) or [])
        supports = [
            pattern_support_by_id[pattern_id]
            for pattern_id in pattern_ids
            if pattern_support_by_id.get(pattern_id) is not None
        ]
        pattern_support = (
            sum(float(value) for value in supports) / len(supports) if supports else None
        )
        result = compute_hypothesis_confidence(
            evidence_confidence,
            pattern_support,
            getattr(claim, "grounding_validity", None),
            pattern_available=bool(supports),
        )
        records.append(
            HypothesisConfidenceRecord(
                claim_id=getattr(claim, "claim_id", None),
                value=result.value,
                qualitative=result.qualitative,
                components=result.components,
                weights=result.weights,
                caps=result.caps,
                reasons=result.reasons,
            )
        )
    return records


def build_analysis_confidence(
    *,
    claims: list[Any],
    evidence: ConfidenceResult,
    pattern: ConfidenceResult,
    hypotheses: list[Hypothesis] | None = None,
    hypothesis_records: list[HypothesisConfidenceRecord] | None = None,
) -> AnalysisConfidence:
    grounding = build_grounding_confidence(claims)
    summary_qualitative: QualitativeConfidence = "low"
    if claims and grounding.value is not None:
        if (
            evidence.value is not None
            and evidence.value >= 0.70
            and grounding.value >= 0.70
        ):
            summary_qualitative = "high"
        elif evidence.value is not None and evidence.value >= 0.45 and grounding.value >= 0.5:
            summary_qualitative = "medium"
    return AnalysisConfidence(
        evidence_confidence=evidence.to_summary(),
        pattern_support=pattern.to_summary(),
        grounding_validity=grounding,
        hypothesis_confidence=list(hypothesis_records or []),
        summary_qualitative=summary_qualitative,
    )


def summarize_confidence_for_result(result: AnalysisResult) -> ConfidenceResult:
    value = result.confidence.evidence_confidence.value
    return ConfidenceResult(
        value=value,
        qualitative=result.confidence.evidence_confidence.qualitative
        or qualitative_from_value(value),
        components=dict(result.confidence.evidence_confidence.components),
        weights=dict(result.confidence.evidence_confidence.weights),
        caps=list(result.confidence.evidence_confidence.caps),
        reasons=list(result.confidence.evidence_confidence.reasons),
        source=result.confidence.evidence_confidence.source,
        available_weight=result.confidence.evidence_confidence.available_weight,
    )
