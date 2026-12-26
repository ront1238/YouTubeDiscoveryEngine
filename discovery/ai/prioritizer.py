from __future__ import annotations

from typing import Any

from discovery.ai.confidence import compute_priority_confidence
from discovery.ai.contracts import (
    Concept,
    DEFAULT_PRIORITY_WEIGHTS,
    MARKET_CONTEXT_KEYS,
    PriorityComponents,
    REQUIRED_PRIORITY_CRITERIA,
)

ROLE_WEIGHTS = {"primary": 1.0, "secondary": 0.75, "supporting": 0.5}


def _get(item: object, name: str, default: object = None) -> object:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _clamp_score(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def _success_label(components: dict[str, float | None]) -> str | None:
    from discovery.ai.confidence import qualitative_from_value

    return qualitative_from_value(
        None
        if components.get("priority_confidence") is None
        else components["priority_confidence"] / 100.0
    )


class IdeaPrioritizer:
    """Test-priority scorer (not a probability of success)."""

    def __init__(
        self,
        *,
        evidence_confidence: float | None = None,
        grounding_validity: float | None = None,
        data_completeness: dict[str, Any] | None = None,
        pattern_support_by_id: dict[str, float | None] | None = None,
    ) -> None:
        self.evidence_confidence = evidence_confidence
        self.grounding_validity = grounding_validity
        self.data_completeness = data_completeness
        self.pattern_support_by_id = dict(pattern_support_by_id or {})

    def _pattern_map(self, patterns: list[object]) -> dict[str, object]:
        mapping: dict[str, object] = {}
        for pattern in patterns:
            pattern_id = _get(pattern, "pattern_id")
            if isinstance(pattern_id, str) and pattern_id:
                mapping[pattern_id] = pattern
        return mapping

    def _pattern_values(
        self, concept: Concept, patterns: list[object]
    ) -> tuple[float | None, float | None, float | None]:
        pattern_map = self._pattern_map(patterns)
        alignment_pairs: list[tuple[float, float]] = []
        quality_values: list[float] = []
        for link in concept.elements_from_observed_patterns:
            if link.validation != "valid":
                continue
            pattern = pattern_map.get(link.pattern_id)
            if pattern is None:
                continue
            status = _get(pattern, "status", "confirmed")
            if status != "confirmed":
                continue
            support = _get(pattern, "pattern_support")
            if support is None and self.pattern_support_by_id.get(link.pattern_id) is not None:
                support = self.pattern_support_by_id[link.pattern_id]
            if isinstance(support, bool) or not isinstance(support, (int, float)):
                continue
            support_value = max(0.0, min(1.0, float(support)))
            role_weight = ROLE_WEIGHTS.get(link.role, 0.5)
            alignment_pairs.append((support_value, role_weight))
            quality_values.append(support_value)
        if not alignment_pairs:
            return None, None, None
        total_role_weight = sum(weight for _value, weight in alignment_pairs)
        alignment = (
            100.0
            * sum(value * weight for value, weight in alignment_pairs)
            / total_role_weight
        )
        quality = 100.0 * sum(quality_values) / len(quality_values)
        average_support = sum(quality_values) / len(quality_values)
        return _clamp_score(alignment), _clamp_score(quality), average_support

    @staticmethod
    def _originality_score(concept: Concept) -> float | None:
        warning = concept.similarity_warning
        if warning is None:
            return None
        if warning.corpus_size < 5:
            # Below the minimum corpus size the guard cannot assess similarity;
            # required originality_differentiation stays NULL (insufficient_data).
            return None
        max_overlap = max(
            (float(match.overlap_ratio) for match in warning.matches), default=0.0
        )
        score = 100.0 * (1.0 - max(0.0, min(1.0, max_overlap)))
        if not (concept.differentiation or concept.differentiation_axes):
            score *= 0.80
        if warning.flagged:
            score = min(score, 40.0)
        return _clamp_score(score)

    @staticmethod
    def _uncertainty_gaps_score(data_completeness: dict[str, Any] | None) -> float | None:
        if not isinstance(data_completeness, dict):
            return None
        ratios = []
        for key in (
            "metadata_coverage",
            "video_stats_coverage",
            "analytics_metric_coverage",
            "channel_snapshot_coverage",
            "channel_metadata_coverage",
        ):
            value = data_completeness.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                ratios.append(max(0.0, min(1.0, float(value))))
        if not ratios:
            return None
        return _clamp_score(100.0 * sum(ratios) / len(ratios))

    def prioritize(
        self,
        concept: Concept,
        patterns: list[object],
        *,
        evidence_confidence: float | None = None,
        grounding_validity: float | None = None,
        data_completeness: dict[str, Any] | None = None,
        pattern_support_by_id: dict[str, float | None] | None = None,
        market_context: dict[str, Any] | None = None,
    ) -> PriorityComponents:
        evidence_conf = (
            evidence_confidence
            if evidence_confidence is not None
            else self.evidence_confidence
        )
        grounding = (
            grounding_validity
            if grounding_validity is not None
            else self.grounding_validity
        )
        completeness = (
            data_completeness
            if data_completeness is not None
            else self.data_completeness
        )
        supports = dict(self.pattern_support_by_id)
        if pattern_support_by_id:
            supports.update(pattern_support_by_id)
        previous_supports = self.pattern_support_by_id
        self.pattern_support_by_id = supports
        try:
            alignment, quality, pattern_support_avg = self._pattern_values(
                concept, patterns
            )
        finally:
            self.pattern_support_by_id = previous_supports
        originality = self._originality_score(concept)
        evidence_quality = (
            _clamp_score(float(evidence_conf) * 100.0)
            if isinstance(evidence_conf, (int, float))
            and not isinstance(evidence_conf, bool)
            else None
        )
        uncertainty_gaps = self._uncertainty_gaps_score(completeness)

        component_values: dict[str, float | None] = {
            "pattern_alignment": alignment,
            "pattern_quality": quality,
            "originality_differentiation": originality,
            "audience_fit": None,
            "evidence_quality": evidence_quality,
            "uncertainty_data_gaps": uncertainty_gaps,
        }
        missing_reasons: dict[str, str] = {}
        if alignment is None:
            missing_reasons["pattern_alignment"] = "no_valid_confirmed_pattern_links"
        if quality is None:
            missing_reasons["pattern_quality"] = "no_confirmed_pattern_support"
        if originality is None:
            missing_reasons["originality_differentiation"] = (
                "similarity_warning_unavailable"
            )
        missing_reasons["audience_fit"] = "audience_fit_null_in_metadata_mvp"
        if evidence_quality is None:
            missing_reasons["evidence_quality"] = "evidence_confidence_unavailable"
        if uncertainty_gaps is None:
            missing_reasons["uncertainty_data_gaps"] = "data_completeness_unavailable"

        required_missing = [
            name for name in REQUIRED_PRIORITY_CRITERIA if component_values[name] is None
        ]
        available = [
            name
            for name, value in component_values.items()
            if value is not None and DEFAULT_PRIORITY_WEIGHTS[name] > 0
        ]
        criterion_coverage = sum(DEFAULT_PRIORITY_WEIGHTS[name] for name in available)

        if required_missing:
            priority_score: float | None = None
            category: str = "insufficient_data"
            weights_used: dict[str, float] = {}
        else:
            available_weight = sum(
                DEFAULT_PRIORITY_WEIGHTS[name] for name in available
            )
            weights_used = {
                name: DEFAULT_PRIORITY_WEIGHTS[name] / available_weight
                for name in available
            }
            raw_score = sum(
                weights_used[name] * float(component_values[name])  # type: ignore[arg-type]
                for name in available
            )
            priority_score = round(_clamp_score(raw_score), 4)
            if priority_score >= 75.0:
                category = "test_first"
            elif priority_score >= 50.0:
                category = "consider"
            else:
                category = "deprioritize"

        confidence = compute_priority_confidence(
            evidence_conf if isinstance(evidence_conf, (int, float)) else None,
            pattern_support_avg,
            grounding if isinstance(grounding, (int, float)) else None,
            criterion_coverage,
        )
        market_payload: dict[str, Any] | None = None
        if market_context is not None:
            market_payload = {}
            for key, value in market_context.items():
                if key not in MARKET_CONTEXT_KEYS:
                    raise ValueError(
                        f"market_context key {key!r} is not allowed; Stage 5 "
                        "Opportunity Score is shown only as market_context"
                    )
                market_payload[key] = value

        return PriorityComponents(
            pattern_alignment=(
                round(alignment, 4) if alignment is not None else None
            ),
            pattern_quality=round(quality, 4) if quality is not None else None,
            originality_differentiation=(
                round(originality, 4) if originality is not None else None
            ),
            audience_fit=None,
            evidence_quality=(
                round(evidence_quality, 4) if evidence_quality is not None else None
            ),
            uncertainty_data_gaps=(
                round(uncertainty_gaps, 4) if uncertainty_gaps is not None else None
            ),
            weights_declared=dict(DEFAULT_PRIORITY_WEIGHTS),
            weights_used=weights_used,
            missing_reasons=missing_reasons,
            criterion_coverage=round(criterion_coverage, 6),
            priority_score=priority_score,
            priority_confidence=confidence.value,
            priority_qualitative_confidence=confidence.qualitative,
            priority_category=category,  # type: ignore[arg-type]
            market_context=market_payload,
        )

    def prioritize_many(
        self,
        concepts: list[Concept],
        patterns: list[object],
        **kwargs: Any,
    ) -> list[PriorityComponents]:
        return [self.prioritize(concept, patterns, **kwargs) for concept in concepts]


def prioritize_concept(
    concept: Concept,
    patterns: list[object],
    *,
    evidence_confidence: float | None = None,
    grounding_validity: float | None = None,
    data_completeness: dict[str, Any] | None = None,
    pattern_support_by_id: dict[str, float | None] | None = None,
    market_context: dict[str, Any] | None = None,
) -> PriorityComponents:
    return IdeaPrioritizer(
        evidence_confidence=evidence_confidence,
        grounding_validity=grounding_validity,
        data_completeness=data_completeness,
        pattern_support_by_id=pattern_support_by_id,
    ).prioritize(
        concept,
        patterns,
        evidence_confidence=evidence_confidence,
        grounding_validity=grounding_validity,
        data_completeness=data_completeness,
        pattern_support_by_id=pattern_support_by_id,
        market_context=market_context,
    )
