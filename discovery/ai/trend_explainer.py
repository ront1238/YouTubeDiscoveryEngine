from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from discovery.ai.confidence import (
    ConfidenceResult,
    build_analysis_confidence,
    build_grounding_confidence,
    build_hypothesis_confidence_records,
    compute_hypothesis_confidence,
    qualitative_from_value,
)
from discovery.ai.contracts import (
    AnalysisResult,
    AnalysisTarget,
    Claim,
    Concept,
    EvidenceBundle,
    EvidenceReference,
    GeneratedConceptRef,
    GroundingConfidence,
    Hypothesis,
    MultiSourceResult,
    Recommendation,
    StatisticalPattern,
    UnverifiableAttribute,
)
from discovery.ai.evidence import (
    EVIDENCE_ALGORITHM_VERSION,
    merge_evidence,
)
from discovery.ai.grounding import GroundingEngine, GroundingOutcome
from discovery.ai.metadata_intelligence import MetadataIntelligenceResult

SCHEMA_VERSION = "stage6-analyst-v1"
ANALYST_ALGORITHM_VERSION = "stage6-analyst-v1"
PROMPT_VERSION = "stage6-prompts-v1"

_NUMBER_RE = re.compile(r"(?<![\w])\d+(?:[.,]\d+)?(?![\w])")


def _fmt(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return "n/a"
        return f"{value:.6f}"
    return str(value)


def _binding(
    evidence_id: str,
    *,
    field: str | None = None,
    value: object,
    unit: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "evidence_id": evidence_id,
        "field": field,
        "value": value,
        "unit": unit,
    }
    return payload


def _evidence_number_values(value: object) -> list[float]:
    numbers: list[float] = []
    if isinstance(value, bool):
        return numbers
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)):
            numbers.append(float(value))
        return numbers
    if isinstance(value, dict):
        for item in value.values():
            numbers.extend(_evidence_number_values(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            numbers.extend(_evidence_number_values(item))
    return numbers


def _summary_numbers_supported(bundle: EvidenceBundle, text: str) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    # Reject high-stakes unit substitution in narrative summaries too.
    from discovery.ai.grounding import (
        _HIGH_STAKES_FAMILIES,
        _statement_families,
        _unit_family,
    )

    mentioned_families = _statement_families(text)
    high_stakes_mentioned = mentioned_families & _HIGH_STAKES_FAMILIES
    if high_stakes_mentioned:
        evidence_families = {
            family
            for reference in bundle.evidence
            if (family := _unit_family(reference.unit)) is not None
        }
        high_stakes_evidence = evidence_families & _HIGH_STAKES_FAMILIES
        for mentioned in high_stakes_mentioned:
            compatible = GroundingEngine._unit_compatible(
                mentioned, sorted(high_stakes_evidence)
            )
            if not compatible:
                return False
    numbers = [match.group(0) for match in _NUMBER_RE.finditer(text)]
    if not numbers:
        return True
    values: list[float] = []
    for reference in bundle.evidence:
        values.extend(_evidence_number_values(reference.value))
    for token in numbers:
        try:
            number = float(token.replace(",", "."))
        except ValueError:
            return False
        if not any(
            abs(number - value) <= max(1e-6, 1e-6 * abs(value))
            or abs(number / 100.0 - value) <= max(1e-6, 1e-6 * abs(value))
            for value in values
        ):
            return False
    return True


@dataclass(slots=True)
class TrendExplanationDraft:
    bundle: EvidenceBundle
    target: AnalysisTarget
    summary: str
    claims: list[Claim]
    observed_facts: list[Claim]
    statistical_patterns: list[StatisticalPattern]
    hypotheses: list[Hypothesis]
    recommendations: list[Recommendation]
    rejected_claims: list[dict[str, object]]
    grounding: GroundingConfidence
    validation: dict[str, object]
    limitations: list[str]
    unverifiable_attributes: list[UnverifiableAttribute]
    pattern_support: ConfidenceResult
    model_metadata: dict[str, Any] = field(default_factory=dict)
    multi_source: dict[str, Any] | None = None
    metadata_summary: dict[str, Any] | None = None


class TrendExplainer:
    """Deterministic trend explanation with optional grounded LLM additions."""

    def explain(
        self,
        bundle: EvidenceBundle,
        metadata_result: MetadataIntelligenceResult | None = None,
        multi_source_result: MultiSourceResult | None = None,
        *,
        language: str = "en",
        llm_payload: dict[str, Any] | None = None,
        llm_source_used: bool = False,
    ) -> TrendExplanationDraft:
        extra_evidence: list[EvidenceReference] = []
        if metadata_result is not None:
            extra_evidence.extend(metadata_result.evidence)
        multi_source_summary: dict[str, Any] | None = None
        if multi_source_result is not None:
            multi_source_summary = {
                "distinct_clusters": multi_source_result.distinct_clusters,
                "multi_source_synthesis": multi_source_result.multi_source_synthesis,
                "sources_count": len(multi_source_result.sources),
                "clusters_count": len(multi_source_result.clusters),
                "thresholds": multi_source_result.thresholds,
                "reason": multi_source_result.reason,
            }
            extra_evidence.append(
                EvidenceReference(
                    evidence_id="multi_source_summary",
                    evidence_type="metadata_summary",
                    source="multi_source_pattern_discovery",
                    value={
                        "distinct_clusters": multi_source_result.distinct_clusters,
                        "multi_source_synthesis": multi_source_result.multi_source_synthesis,
                        "sources_count": len(multi_source_result.sources),
                        "clusters_count": len(multi_source_result.clusters),
                        "thresholds": multi_source_result.thresholds,
                    },
                    unit=None,
                    video_ids=[],
                    snapshot_ids=[],
                    metadata={"reason": multi_source_result.reason},
                )
            )
        if extra_evidence:
            bundle = merge_evidence(bundle, extra_evidence)

        evidence_by_id = {reference.evidence_id: reference for reference in bundle.evidence}
        limitations = list(bundle.limitations)
        if metadata_result is not None:
            for limitation in metadata_result.limitations:
                if limitation not in limitations:
                    limitations.append(limitation)
        if multi_source_result is not None:
            limitations.append(
                "Multi-source clusters are based on pattern-text similarity and "
                "source diversity; they are not a probability of success or proof "
                "of originality."
            )
        actual_llm_used = bool(
            llm_source_used
            and isinstance(llm_payload, dict)
            and (
                llm_payload.get("summary")
                or llm_payload.get("hypotheses")
                or llm_payload.get("recommendations")
            )
        )
        if actual_llm_used:
            limitations.append(
                "LLM interpretation was used only for grounded narrative/claims; "
                "deterministic metrics and patterns remain the factual basis."
            )

        observed_facts: list[Claim] = []
        hypotheses: list[Hypothesis] = []
        recommendations: list[Recommendation] = []
        observed_counter = 0

        def add_fact(
            statement: str,
            evidence_ids: list[str],
            bindings: list[dict[str, Any]],
            *,
            claim_kind: str = "observed_metric",
        ) -> Claim | None:
            nonlocal observed_counter
            if not evidence_ids or any(evidence_id not in evidence_by_id for evidence_id in evidence_ids):
                return None
            observed_counter += 1
            claim = Claim(
                claim_id=f"fact_{observed_counter}",
                claim_type="observed_fact",
                claim_kind=claim_kind,
                statement=statement,
                evidence_ids=evidence_ids,
                bindings=bindings,
                grounding_status="unverified_claim",
                grounding_validity=0.5,
                confidence=bundle.evidence_confidence,
                limitations=[
                    "Observed from stored historical metadata/statistics bounded by as_of."
                ],
            )
            observed_facts.append(claim)
            return claim

        trend_info = bundle.trend or {}
        trend_metrics = {
            reference.evidence_id: reference
            for reference in bundle.evidence
            if reference.evidence_type == "trend_metric"
        }

        status = trend_info.get("status")
        if "trend_metric_trend_score" in evidence_by_id and isinstance(
            trend_info.get("trend_score"), (int, float)
        ):
            score_ref = evidence_by_id["trend_metric_trend_score"]
            score_value = trend_info["trend_score"]
            add_fact(
                f"The stored trend has status {status} and Trend Score "
                f"{_fmt(score_value)} (bounded by as_of).",
                ["trend_metric_trend_score"],
                [
                    _binding(
                        "trend_metric_trend_score",
                        value=score_value,
                        unit="score",
                    )
                ],
                claim_kind="trend_score",
            )

        for field_name, label in (
            ("content_growth_score", "content growth score"),
            ("view_growth_score", "view growth score"),
            ("channel_spread_score", "channel spread score"),
            ("outlier_density_score", "outlier density score"),
            ("recency_score", "recency score"),
            ("data_confidence_score", "trend data confidence score"),
        ):
            evidence_id = f"trend_metric_{field_name}"
            value = trend_info.get(field_name)
            reference = evidence_by_id.get(evidence_id)
            if (
                reference is None
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
            ):
                continue
            add_fact(
                f"Observed {label} is {_fmt(value)}.",
                [evidence_id],
                [
                    _binding(
                        evidence_id,
                        value=value,
                        unit=reference.unit,
                    )
                ],
                claim_kind=field_name,
            )

        if (
            "trend_metric_videos_count" in evidence_by_id
            and "trend_metric_channels_count" in evidence_by_id
            and isinstance(trend_info.get("videos_count"), int)
            and isinstance(trend_info.get("channels_count"), int)
        ):
            videos_count = int(trend_info["videos_count"])
            channels_count = int(trend_info["channels_count"])
            add_fact(
                f"Trend group contains {videos_count} videos across "
                f"{channels_count} channels at as_of.",
                ["trend_metric_videos_count", "trend_metric_channels_count"],
                [
                    _binding(
                        "trend_metric_videos_count",
                        value=videos_count,
                        unit="count",
                    ),
                    _binding(
                        "trend_metric_channels_count",
                        value=channels_count,
                        unit="count",
                    ),
                ],
                claim_kind="trend_volume",
            )

        opportunity = bundle.opportunity
        if isinstance(opportunity, dict) and "opportunity_summary" in evidence_by_id:
            opportunity_ref = evidence_by_id["opportunity_summary"]
            bindings: list[dict[str, Any]] = []
            parts: list[str] = []
            if isinstance(opportunity.get("opportunity_score"), (int, float)) and not isinstance(
                opportunity.get("opportunity_score"), bool
            ):
                score_val = opportunity["opportunity_score"]
                parts.append(f"Opportunity Score {_fmt(score_val)}")
                bindings.append(
                    _binding(
                        "opportunity_summary",
                        field="opportunity_score",
                        value=score_val,
                    )
                )
            if isinstance(opportunity.get("potential_score"), (int, float)) and not isinstance(
                opportunity.get("potential_score"), bool
            ):
                potential_val = opportunity["potential_score"]
                parts.append(f"Potential Score {_fmt(potential_val)}")
                bindings.append(
                    _binding(
                        "opportunity_summary",
                        field="potential_score",
                        value=potential_val,
                    )
                )
            if isinstance(opportunity.get("evidence_confidence"), (int, float)) and not isinstance(
                opportunity.get("evidence_confidence"), bool
            ):
                conf_val = opportunity["evidence_confidence"]
                parts.append(f"Evidence Confidence {_fmt(conf_val)}")
                bindings.append(
                    _binding(
                        "opportunity_summary",
                        field="evidence_confidence",
                        value=conf_val,
                    )
                )
            if parts:
                category = opportunity.get("category")
                add_fact(
                    "Stage 5 market context: "
                    + "; ".join(parts)
                    + f"; category {category} (market context only, not probability of success).",
                    ["opportunity_summary"],
                    bindings,
                    claim_kind="market_context",
                )

        independent_ref = evidence_by_id.get("independent_channels_summary")
        if independent_ref is not None and isinstance(independent_ref.value, dict):
            unique_channels = independent_ref.value.get("unique_channels")
            if isinstance(unique_channels, int) and not isinstance(unique_channels, bool):
                add_fact(
                    f"Evidence sample contains {unique_channels} independent channels.",
                    ["independent_channels_summary"],
                    [
                        _binding(
                            "independent_channels_summary",
                            field="unique_channels",
                            value=unique_channels,
                        )
                    ],
                    claim_kind="independent_channels",
                )

        if (
            "metadata_summary" in evidence_by_id
            and isinstance(metadata_result, MetadataIntelligenceResult)
        ):
            metadata_summary_value = evidence_by_id["metadata_summary"].value
            if isinstance(metadata_summary_value, dict):
                bindings = []
                parts = []
                for field_name, label in (
                    ("successful_videos", "successful videos"),
                    ("other_videos", "other evaluated videos"),
                    ("total_videos", "total sample videos"),
                ):
                    value = metadata_summary_value.get(field_name)
                    if isinstance(value, int) and not isinstance(value, bool):
                        parts.append(f"{label} {value}")
                        bindings.append(
                            _binding(
                                "metadata_summary",
                                field=field_name,
                                value=value,
                                unit="count",
                            )
                        )
                if parts:
                    add_fact(
                        "Metadata evaluation sample: " + "; ".join(parts) + ".",
                        ["metadata_summary"],
                        bindings,
                        claim_kind="metadata_sample",
                    )

        if (
            multi_source_result is not None
            and "multi_source_summary" in evidence_by_id
            and isinstance(multi_source_result.distinct_clusters, int)
        ):
            distinct_clusters = multi_source_result.distinct_clusters
            synthesis = multi_source_result.multi_source_synthesis
            bindings = [
                _binding(
                    "multi_source_summary",
                    field="distinct_clusters",
                    value=distinct_clusters,
                )
            ]
            statement = (
                f"Multi-source discovery found {distinct_clusters} independent "
                "pattern cluster(s)"
            )
            if isinstance(synthesis, (int, float)) and not isinstance(synthesis, bool):
                statement += f" with synthesis score {_fmt(synthesis)}"
                bindings.append(
                    _binding(
                        "multi_source_summary",
                        field="multi_source_synthesis",
                        value=synthesis,
                    )
                )
            statement += "."
            add_fact(
                statement,
                ["multi_source_summary"],
                bindings,
                claim_kind="multi_source",
            )

        statistical_patterns: list[StatisticalPattern] = []
        if metadata_result is not None:
            statistical_patterns = list(metadata_result.patterns)
            confirmed_ids = [
                pattern.pattern_id
                for pattern in statistical_patterns
                if pattern.status == "confirmed" and pattern.pattern_support is not None
            ]
            best_pattern = max(
                (
                    pattern
                    for pattern in statistical_patterns
                    if pattern.status == "confirmed" and pattern.pattern_support is not None
                ),
                key=lambda pattern: (pattern.pattern_support or 0.0, pattern.pattern_id),
                default=None,
            )
            evidence_ids_for_hypothesis = (
                list(best_pattern.evidence_ids) if best_pattern is not None else []
            )
            if evidence_ids_for_hypothesis:
                statement = (
                    "Possible explanation: the repeated observable metadata pattern "
                    "may reflect viewer preference, packaging conventions, or "
                    "distribution effects; this is a hypothesis, not a confirmed cause."
                )
                hypotheses.append(
                    Hypothesis(
                        claim_id="hypothesis_primary",
                        claim_type="hypothesis",
                        claim_kind="possible_explanation",
                        statement=statement,
                        evidence_ids=[
                            evidence_id
                            for evidence_id in evidence_ids_for_hypothesis
                            if evidence_id in evidence_by_id
                        ],
                        bindings=[],
                        grounding_status="unverified_claim",
                        grounding_validity=0.5,
                        confidence=None,
                        limitations=[
                            "Hypotheses are not confirmed facts; metadata is correlational."
                        ],
                        pattern_ids=[
                            pattern_id
                            for pattern_id in confirmed_ids[:3]
                        ],
                        alternative_explanations=[
                            "Seasonality or external event timing.",
                            "Platform recommendation/distribution shifts.",
                            "Sample composition or collection coverage artifacts.",
                        ],
                    )
                )
                hypotheses.append(
                    Hypothesis(
                        claim_id="hypothesis_alternative",
                        claim_type="hypothesis",
                        claim_kind="alternative_explanation",
                        statement=(
                            "Alternative explanation: seasonality, platform "
                            "distribution shifts, or collection coverage changes may "
                            "partly explain the observed trend."
                        ),
                        evidence_ids=[
                            evidence_id
                            for evidence_id in (
                                ["trend_summary"]
                                if "trend_summary" in evidence_by_id
                                else evidence_ids_for_hypothesis
                            )
                            if evidence_id in evidence_by_id
                        ],
                        bindings=[],
                        grounding_status="unverified_claim",
                        grounding_validity=0.5,
                        confidence=None,
                        limitations=[
                            "No causal attribution is tested by metadata analysis."
                        ],
                        pattern_ids=list(confirmed_ids[:3]),
                        alternative_explanations=[
                            "Data are descriptive; alternative causes were not ruled out."
                        ],
                    )
                )

        if "trend_summary" in evidence_by_id:
            recommendations.append(
                Recommendation(
                    claim_id="recommendation_pilot",
                    claim_type="recommendation",
                    claim_kind="testing_priority",
                    statement=(
                        "Test the strongest observed metadata pattern in a small "
                        "original pilot before scaling production."
                    ),
                    evidence_ids=[
                        item.evidence_id
                        for item in bundle.evidence
                        if item.evidence_id
                        in {
                            "trend_summary",
                            "independent_channels_summary",
                            "metadata_summary",
                        }
                    ]
                    or ["trend_summary"],
                    bindings=[],
                    grounding_status="unverified_claim",
                    grounding_validity=0.5,
                    confidence=None,
                    limitations=[
                        "Recommendation is a testing prioritization, not a success forecast."
                    ],
                    rationale="Observed patterns and sample coverage support a bounded pilot.",
                )
            )
        if "data_completeness" in evidence_by_id:
            recommendations.append(
                Recommendation(
                    claim_id="recommendation_data",
                    claim_type="recommendation",
                    claim_kind="data_collection",
                    statement=(
                        "Collect additional historical snapshots and independent "
                        "channels to raise evidence confidence and confirm patterns."
                    ),
                    evidence_ids=["data_completeness"],
                    bindings=[],
                    grounding_status="unverified_claim",
                    grounding_validity=0.5,
                    confidence=None,
                    limitations=[
                        "More data collection does not guarantee pattern persistence."
                    ],
                    rationale="Completeness and channel coverage remain limiting factors.",
                )
            )

        # Optional grounded LLM additions: only hypotheses/recommendations and
        # a validated narrative summary; LLM cannot add observed facts/patterns.
        if isinstance(llm_payload, dict):
            raw_hypotheses = llm_payload.get("hypotheses")
            if isinstance(raw_hypotheses, list):
                for index, item in enumerate(raw_hypotheses, 1):
                    if not isinstance(item, dict):
                        continue
                    statement = item.get("statement")
                    evidence_ids = item.get("evidence_ids")
                    if not isinstance(statement, str) or not statement.strip() or not isinstance(evidence_ids, list):
                        continue
                    safe_evidence_ids = [
                        str(evidence_id)
                        for evidence_id in evidence_ids
                        if isinstance(evidence_id, str) and evidence_id in evidence_by_id
                    ]
                    try:
                        hypotheses.append(
                            Hypothesis(
                                claim_id=f"llm_hypothesis_{index}",
                                claim_type="hypothesis",
                                claim_kind=str(item.get("claim_kind") or "llm_hypothesis"),
                                statement=statement.strip(),
                                evidence_ids=safe_evidence_ids,
                                bindings=[],
                                grounding_status="unverified_claim",
                                grounding_validity=0.5,
                                limitations=[
                                    "LLM interpretation; hypotheses remain unverified explanations."
                                ],
                                pattern_ids=[
                                    str(pattern_id)
                                    for pattern_id in (item.get("pattern_ids") or [])
                                    if isinstance(pattern_id, str)
                                ],
                                alternative_explanations=[
                                    str(value)
                                    for value in (item.get("alternative_explanations") or [])
                                    if isinstance(value, (str, int, float))
                                ],
                            )
                        )
                    except Exception:
                        continue
            raw_recommendations = llm_payload.get("recommendations")
            if isinstance(raw_recommendations, list):
                for index, item in enumerate(raw_recommendations, 1):
                    if not isinstance(item, dict):
                        continue
                    statement = item.get("statement")
                    evidence_ids = item.get("evidence_ids")
                    if not isinstance(statement, str) or not statement.strip() or not isinstance(evidence_ids, list):
                        continue
                    safe_evidence_ids = [
                        str(evidence_id)
                        for evidence_id in evidence_ids
                        if isinstance(evidence_id, str) and evidence_id in evidence_by_id
                    ]
                    try:
                        recommendations.append(
                            Recommendation(
                                claim_id=f"llm_recommendation_{index}",
                                claim_type="recommendation",
                                claim_kind=str(item.get("claim_kind") or "llm_recommendation"),
                                statement=statement.strip(),
                                evidence_ids=safe_evidence_ids,
                                bindings=[],
                                grounding_status="unverified_claim",
                                grounding_validity=0.5,
                                limitations=[
                                    "LLM suggestion; grounded only in cited evidence."
                                ],
                                rationale=(
                                    str(item.get("rationale"))
                                    if item.get("rationale") is not None
                                    else None
                                ),
                            )
                        )
                    except Exception:
                        continue

        all_claims: list[Claim] = [
            *observed_facts,
            *statistical_patterns,
            *hypotheses,
            *recommendations,
        ]
        grounding_engine = GroundingEngine(bundle)
        # Deterministic claims are validated as deterministic; LLM-added claims
        # get a stricter source flag below if any.
        deterministic_claim_ids = {
            claim.claim_id
            for claim in [*observed_facts, *statistical_patterns, *recommendations[:2], *hypotheses[:2]]
            if not claim.claim_id.startswith("llm_")
        }
        validated_claims: list[Claim] = []
        rejected: list[dict[str, object]] = []
        for claim in all_claims:
            source = "llm" if claim.claim_id.startswith("llm_") else "deterministic"
            outcome = grounding_engine.validate_claims([claim], source=source)
            validated_claims.extend(outcome.claims)
            rejected.extend(outcome.rejected_claims)
        grounding = build_grounding_confidence(validated_claims)
        claims_by_id = {claim.claim_id: claim for claim in validated_claims}
        observed_projection = [
            claim
            for claim in validated_claims
            if claim.claim_type == "observed_fact"
            and claim.grounding_status != "invalid_grounding"
        ]
        pattern_projection = [
            claim
            for claim in validated_claims
            if claim.claim_type == "statistical_pattern"
            and claim.grounding_status != "invalid_grounding"
        ]
        hypothesis_projection = [
            claim
            for claim in validated_claims
            if claim.claim_type == "hypothesis"
            and claim.grounding_status != "invalid_grounding"
        ]
        recommendation_projection = [
            claim
            for claim in validated_claims
            if claim.claim_type == "recommendation"
            and claim.grounding_status != "invalid_grounding"
        ]
        # Ensure specialized projection classes and exact content match claims.
        statistical_patterns_valid: list[StatisticalPattern] = [
            claim
            for claim in pattern_projection
            if isinstance(claim, StatisticalPattern)
        ]
        hypotheses_valid: list[Hypothesis] = [
            claim for claim in hypothesis_projection if isinstance(claim, Hypothesis)
        ]
        recommendations_valid: list[Recommendation] = [
            claim
            for claim in recommendation_projection
            if isinstance(claim, Recommendation)
        ]
        observed_valid: list[Claim] = [
            claim for claim in observed_projection if isinstance(claim, Claim)
        ]

        # Hypothesis confidence records.
        support_map = {
            pattern.pattern_id: pattern.pattern_support
            for pattern in statistical_patterns_valid
        }
        hypothesis_records = build_hypothesis_confidence_records(
            validated_claims,
            evidence_confidence=bundle.evidence_confidence,
            pattern_support_by_id=support_map,
        )
        # Update hypothesis claims with computed confidence if present.
        confidence_by_id = {
            record.claim_id: record.value
            for record in hypothesis_records
            if record.claim_id is not None
        }
        updated_claims: list[Claim] = []
        for claim in validated_claims:
            if isinstance(claim, Hypothesis) and claim.claim_id in confidence_by_id:
                payload = claim.model_dump()
                payload["hypothesis_confidence"] = confidence_by_id[claim.claim_id]
                updated = Hypothesis.model_validate(payload)
                updated_claims.append(updated)
            else:
                updated_claims.append(claim)
        validated_claims = updated_claims
        claims_by_id = {claim.claim_id: claim for claim in validated_claims}
        # Rebuild projections from updated claims so strict projection checks pass.
        observed_valid = [
            claims_by_id[c.claim_id]
            for c in observed_valid
            if c.claim_id in claims_by_id
        ]
        statistical_patterns_valid = [
            claims_by_id[c.claim_id]
            for c in statistical_patterns_valid
            if c.claim_id in claims_by_id and isinstance(claims_by_id[c.claim_id], StatisticalPattern)
        ]
        hypotheses_valid = [
            claims_by_id[c.claim_id]
            for c in hypotheses_valid
            if c.claim_id in claims_by_id and isinstance(claims_by_id[c.claim_id], Hypothesis)
        ]
        recommendations_valid = [
            claims_by_id[c.claim_id]
            for c in recommendations_valid
            if c.claim_id in claims_by_id and isinstance(claims_by_id[c.claim_id], Recommendation)
        ]

        # Pattern support summary across confirmed patterns.
        confirmed_supports = [
            float(pattern.pattern_support)
            for pattern in statistical_patterns_valid
            if pattern.status == "confirmed" and pattern.pattern_support is not None
        ]
        if confirmed_supports:
            average_support = sum(confirmed_supports) / len(confirmed_supports)
            pattern_support_result = ConfidenceResult(
                value=round(average_support, 6),
                qualitative=qualitative_from_value(average_support),
                components={
                    "mean_confirmed_pattern_support": round(average_support, 6),
                },
                weights={"mean_confirmed_pattern_support": 1.0},
                caps=[],
                reasons=[
                    "aggregated_support_of_confirmed_patterns",
                    f"confirmed_patterns_count={len(confirmed_supports)}",
                ],
                source="confirmed_patterns",
                available_weight=1.0,
            )
        else:
            pattern_support_result = ConfidenceResult(
                value=None,
                qualitative=None,
                components={"mean_confirmed_pattern_support": None},
                weights={},
                caps=[],
                reasons=["no_confirmed_patterns"],
                source="confirmed_patterns",
                available_weight=None,
            )

        label = bundle.target.label or (
            trend_info.get("label") if isinstance(trend_info, dict) else None
        ) or bundle.target.key
        if language.lower().startswith("ru"):
            summary = (
                f"Тренд «{label}»: статус {status}; подтверждённых метаданных-паттернов: "
                f"{len(statistical_patterns_valid) if statistical_patterns_valid else 0}; "
                f"независимых каналов в выборке: "
                f"{(bundle.data_completeness or {}).get('channel_count', 0)}. "
                "Выводы описательные, основаны на исторических метаданных и требуют проверки."
            )
        else:
            summary = (
                f"Trend '{label}': status {status}; confirmed metadata patterns: "
                f"{sum(1 for p in statistical_patterns_valid if p.status == 'confirmed')}; "
                f"channels sampled: "
                f"{(bundle.data_completeness or {}).get('channel_count', 0)}. "
                "Findings are descriptive, based on historical metadata, and require "
                "verification before production."
            )
        if isinstance(llm_payload, dict) and isinstance(llm_payload.get("summary"), str):
            llm_summary = llm_payload["summary"].strip()
            if llm_summary and _summary_numbers_supported(bundle, llm_summary):
                summary = (
                    ("LLM interpretation (grounded, unverified): " + llm_summary + " " + summary)
                    if not language.lower().startswith("ru")
                    else ("Интерпретация LLM (непроверенная): " + llm_summary + " " + summary)
                )

        model_metadata: dict[str, Any] = {
            "mode": "hybrid" if actual_llm_used else "deterministic",
            "llm_used": actual_llm_used,
            "algorithm_version": ANALYST_ALGORITHM_VERSION,
            "schema_version": SCHEMA_VERSION,
            "prompt_version": PROMPT_VERSION if actual_llm_used else None,
            "evidence_algorithm_version": EVIDENCE_ALGORITHM_VERSION,
        }
        unverifiable_attributes = (
            [
                UnverifiableAttribute(attribute=item["attribute"], reason=item["reason"])
                for item in metadata_result.unverifiable_attributes
            ]
            if metadata_result is not None
            else [
                UnverifiableAttribute(
                    attribute="audience", reason="not_measured_from_metadata"
                ),
                UnverifiableAttribute(
                    attribute="mechanic", reason="not_observable_from_metadata"
                ),
            ]
        )
        validation = {
            "grounding": {
                "rejected_claims": rejected,
                "source": "deterministic+llm" if actual_llm_used else "deterministic",
            },
            "evidence_completeness": bundle.data_completeness,
            "evidence_freshness": bundle.data_freshness,
        }
        return TrendExplanationDraft(
            bundle=bundle,
            target=bundle.target,
            summary=summary,
            claims=validated_claims,
            observed_facts=observed_valid,
            statistical_patterns=statistical_patterns_valid,
            hypotheses=hypotheses_valid,
            recommendations=recommendations_valid,
            rejected_claims=rejected,
            grounding=grounding,
            validation=validation,
            limitations=limitations,
            unverifiable_attributes=unverifiable_attributes,
            pattern_support=pattern_support_result,
            model_metadata=model_metadata,
            multi_source=multi_source_summary,
            metadata_summary=metadata_result.summary if metadata_result is not None else None,
        )


def build_analysis_result(
    draft: TrendExplanationDraft,
    *,
    analysis_id: str,
    as_of: datetime,
    calculated_at: datetime,
    created_at: datetime | None = None,
    analysis_type: str = "trend_explanation",
    generated_concepts: list[GeneratedConceptRef] | None = None,
    provenance: dict[str, Any] | None = None,
    model_metadata: dict[str, Any] | None = None,
    languages: dict[str, str] | None = None,
    status: str | None = None,
    extra_limitations: list[str] | None = None,
) -> AnalysisResult:
    evidence_confidence = ConfidenceResult(
        value=draft.bundle.evidence_confidence,
        qualitative=qualitative_from_value(draft.bundle.evidence_confidence),
        components=dict(draft.bundle.confidence_components),
        weights={},
        caps=list(draft.bundle.confidence_caps),
        reasons=list(draft.bundle.confidence_reasons),
        source="evidence_bundle",
        available_weight=None,
    )
    hypothesis_records = build_hypothesis_confidence_records(
        draft.claims,
        evidence_confidence=draft.bundle.evidence_confidence,
        pattern_support_by_id={
            pattern.pattern_id: pattern.pattern_support
            for pattern in draft.statistical_patterns
        },
    )
    analysis_confidence = build_analysis_confidence(
        claims=draft.claims,
        evidence=evidence_confidence,
        pattern=draft.pattern_support,
        hypotheses=draft.hypotheses,
        hypothesis_records=hypothesis_records,
    )
    if not draft.claims:
        analysis_confidence = analysis_confidence.model_copy(
            update={"summary_qualitative": "low"}
        )
    limitations = list(draft.limitations)
    for item in extra_limitations or []:
        if item not in limitations:
            limitations.append(item)
    if status is None:
        confirmed_patterns = [
            pattern
            for pattern in draft.statistical_patterns
            if pattern.status == "confirmed"
        ]
        video_count = int((draft.bundle.data_completeness or {}).get("video_count", 0) or 0)
        if video_count == 0 or not draft.claims or not confirmed_patterns:
            status = "insufficient_data"
        elif draft.rejected_claims:
            status = "partial"
        else:
            status = "completed"
    payload = {
        "analysis_id": analysis_id,
        "analysis_type": analysis_type,
        "schema_version": SCHEMA_VERSION,
        "target": draft.target,
        "as_of": as_of,
        "calculated_at": calculated_at,
        "created_at": created_at if created_at is not None else calculated_at,
        "languages": dict(languages or {}),
        "status": status,
        "summary": draft.summary,
        "claims": [claim.model_dump() for claim in draft.claims],
        "observed_facts": [claim.model_dump() for claim in draft.observed_facts],
        "statistical_patterns": [
            pattern.model_dump() for pattern in draft.statistical_patterns
        ],
        "hypotheses": [
            hypothesis.model_dump() for hypothesis in draft.hypotheses
        ],
        "recommendations": [
            recommendation.model_dump() for recommendation in draft.recommendations
        ],
        "unverifiable_attributes": [
            item.model_dump() for item in draft.unverifiable_attributes
        ],
        "generated_concepts": [
            concept.model_dump() for concept in (generated_concepts or [])
        ],
        "confidence": analysis_confidence.model_dump(),
        "validation": draft.validation,
        "limitations": limitations,
        "evidence": [reference.model_dump() for reference in draft.bundle.evidence],
        "evidence_fingerprint": draft.bundle.evidence_fingerprint,
        "provenance": dict(provenance or {}),
        "model_metadata": dict(model_metadata or draft.model_metadata),
    }
    return AnalysisResult.model_validate(payload)


def explain_trend(
    bundle: EvidenceBundle,
    metadata_result: MetadataIntelligenceResult | None = None,
    multi_source_result: MultiSourceResult | None = None,
    *,
    analysis_id: str = "analysis-1",
    as_of: datetime | None = None,
    calculated_at: datetime | None = None,
    language: str = "en",
    llm_payload: dict[str, Any] | None = None,
    llm_source_used: bool = False,
    generated_concepts: list[GeneratedConceptRef] | None = None,
    provenance: dict[str, Any] | None = None,
    model_metadata: dict[str, Any] | None = None,
    languages: dict[str, str] | None = None,
) -> AnalysisResult:
    draft = TrendExplainer().explain(
        bundle,
        metadata_result,
        multi_source_result,
        language=language,
        llm_payload=llm_payload,
        llm_source_used=llm_source_used,
    )
    resolved_calculated_at = calculated_at or bundle.calculated_at
    return build_analysis_result(
        draft,
        analysis_id=analysis_id,
        as_of=as_of or bundle.as_of,
        calculated_at=resolved_calculated_at,
        generated_concepts=generated_concepts,
        provenance=provenance,
        model_metadata=model_metadata,
        languages=languages,
    )
