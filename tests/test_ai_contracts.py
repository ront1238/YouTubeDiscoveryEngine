from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from discovery.ai.contracts import (
    AIRequest,
    AIResponse,
    AnalysisConfidence,
    AnalysisResult,
    AnalysisTarget,
    BudgetReservation,
    BudgetUsage,
    Claim,
    Concept,
    EvidenceBundle,
    EvidenceReference,
    GroundingConfidence,
    Hypothesis,
    MultiSourceResult,
    PriorityComponents,
    Recommendation,
    SimilarityWarning,
    StatisticalPattern,
)

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
CALCULATED_AT = AS_OF + timedelta(minutes=5)


def make_claim(
    claim_id: str = "c1",
    *,
    claim_type: str = "observed_fact",
    grounding_status: str = "verified",
    grounding_validity: float | None = None,
    **extra,
) -> Claim:
    if grounding_validity is None:
        grounding_validity = {
            "verified": 1.0,
            "unverified_claim": 0.5,
            "invalid_grounding": 0.0,
        }[grounding_status]
    payload = {
        "claim_id": claim_id,
        "claim_type": claim_type,
        "statement": "Observed value",
        "evidence_ids": ["ev_1"],
        "grounding_status": grounding_status,
        "grounding_validity": grounding_validity,
        "confidence": 0.8 if claim_type in {"observed_fact", "statistical_pattern"} else 0.5,
        **extra,
    }
    return Claim(**payload)


def make_pattern(claim_id: str = "p1", **extra) -> StatisticalPattern:
    payload = {
        "claim_id": claim_id,
        "statement": "Pattern statement",
        "evidence_ids": ["ev_1"],
        "grounding_status": "verified",
        "grounding_validity": 1.0,
        "pattern_id": "pattern_1",
        "feature": "format",
        "description": "Short videos dominate successful set",
        "status": "confirmed",
        "n": 10,
        "k": 6,
        "supporting_channels": 3,
        "supporting_channel_ids": ["c1", "c2", "c3"],
        "supporting_video_ids": ["v1", "v2", "v3", "v4", "v5", "v6"],
        "group_rate": 0.6,
        "baseline_rate": 0.3,
        "lift": 2.0,
        "pattern_support": 0.72,
        **extra,
    }
    return StatisticalPattern(**payload)


def make_analysis_result(
    claims=None,
    *,
    observed_facts=None,
    statistical_patterns=None,
    hypotheses=None,
    recommendations=None,
    rejected_claims=None,
    generated_concepts=None,
):
    claims = list(claims or [])
    verified = sum(1 for c in claims if c.grounding_status == "verified")
    unverified = sum(1 for c in claims if c.grounding_status == "unverified_claim")
    invalid = sum(1 for c in claims if c.grounding_status == "invalid_grounding")
    mean = (
        sum(float(c.grounding_validity) for c in claims) / len(claims)
        if claims
        else None
    )
    validation = {}
    if rejected_claims is not None:
        validation = {"grounding": {"rejected_claims": rejected_claims}}
    return AnalysisResult(
        analysis_id="analysis-1",
        analysis_type="trend_explanation",
        schema_version="stage6-analyst-v1",
        target=AnalysisTarget(type="trend", id="1", key="trend-key", label="Trend"),
        as_of=AS_OF,
        calculated_at=CALCULATED_AT,
        created_at=CALCULATED_AT,
        languages={"analysis": "ru", "concepts": "ru"},
        status="completed",
        summary="Краткий вывод",
        claims=claims,
        observed_facts=list(observed_facts or []),
        statistical_patterns=list(statistical_patterns or []),
        hypotheses=list(hypotheses or []),
        recommendations=list(recommendations or []),
        generated_concepts=list(generated_concepts or []),
        confidence=AnalysisConfidence(
            evidence_confidence={"value": 0.8, "qualitative": "high"},
            pattern_support={"value": 0.72, "qualitative": "high"},
            grounding_validity=GroundingConfidence(
                value=mean,
                qualitative="high" if mean is not None and mean >= 0.7 else "low",
                total_claims=len(claims),
                verified_claims=verified,
                unverified_claims=unverified,
                invalid_claims=invalid,
            ),
        ),
        validation=validation,
        evidence=[
            EvidenceReference(
                evidence_id="ev_1",
                evidence_type="trend_metric",
                source="Trend.windows.7d",
                value=0.5,
            )
        ],
        evidence_fingerprint="f" * 64,
        provenance={"algorithm_version": "stage6-analyst-v1"},
        model_metadata={"mode": "deterministic"},
    )


def test_ai_request_validation_bounds_and_extra_forbidden():
    request = AIRequest(
        task="trend_explanation",
        system_prompt="system",
        input_payload={"a": 1},
        max_output_tokens=100,
        temperature=0.0,
    )
    assert request.max_output_tokens == 100
    with pytest.raises(ValidationError):
        AIRequest(task="x", max_output_tokens=0)
    with pytest.raises(ValidationError):
        AIRequest(task="x", max_output_tokens=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        AIRequest(task="x", max_output_tokens=10, temperature=2.5)
    with pytest.raises(ValidationError):
        AIRequest(task="", max_output_tokens=10)
    with pytest.raises(ValidationError):
        AIRequest(task="x", max_output_tokens=10, unexpected=1)  # type: ignore[call-arg]


def test_ai_response_utc_and_bounds():
    response = AIResponse(
        provider="local",
        model="m",
        response_hash="r" * 64,
        request_hash="q" * 64,
        received_at="2026-01-01T15:00:00+03:00",
        input_tokens=10,
        output_tokens=5,
    )
    assert response.received_at == AS_OF
    assert response.received_at.utcoffset() == timedelta(0)
    assert response.received_at.tzinfo is UTC
    with pytest.raises(ValidationError):
        AIResponse(
            provider="local",
            model="m",
            response_hash="r",
            request_hash="q",
            received_at=AS_OF,
            input_tokens=-1,
        )
    with pytest.raises(ValidationError):
        AIResponse(
            provider="local",
            model="m",
            response_hash="r",
            request_hash="q",
            received_at="not-a-date",
        )


def test_evidence_bundle_timestamps_nulls_and_confidence_bounds():
    bundle = EvidenceBundle(
        target=AnalysisTarget(type="trend", id="1", key="k"),
        as_of="2026-01-01T12:00:00Z",
        calculated_at="2026-01-01T12:05:00Z",
        evidence_fingerprint="f" * 64,
        evidence_confidence=None,
    )
    assert bundle.as_of == AS_OF
    assert bundle.as_of.utcoffset() == timedelta(0)
    assert bundle.calculated_at == CALCULATED_AT
    assert bundle.evidence_confidence is None
    assert bundle.limitations == []
    with pytest.raises(ValidationError):
        EvidenceBundle(
            target=AnalysisTarget(type="trend", id="1", key="k"),
            as_of=AS_OF,
            calculated_at=AS_OF - timedelta(seconds=1),
            evidence_fingerprint="f",
        )
    with pytest.raises(ValidationError):
        EvidenceBundle(
            target=AnalysisTarget(type="trend", id="1", key="k"),
            as_of=AS_OF,
            calculated_at=CALCULATED_AT,
            evidence_fingerprint="f",
            evidence_confidence=1.2,
        )
    with pytest.raises(ValidationError):
        EvidenceBundle(
            target=AnalysisTarget(type="trend", id="1", key="k"),
            as_of=AS_OF,
            calculated_at=CALCULATED_AT,
            evidence_fingerprint="f",
            evidence_confidence=True,  # type: ignore[arg-type]
        )


def test_claim_grounding_validation_and_confidence_bounds():
    assert make_claim("v", grounding_status="verified").grounding_validity == 1.0
    assert make_claim("u", grounding_status="unverified_claim").grounding_validity == 0.5
    assert make_claim("i", grounding_status="invalid_grounding").grounding_validity == 0.0

    with pytest.raises(ValidationError):
        make_claim("bad-v", grounding_status="verified", grounding_validity=0.99)
    with pytest.raises(ValidationError):
        make_claim("bad-u", grounding_status="unverified_claim", grounding_validity=0.4)
    with pytest.raises(ValidationError):
        make_claim("bad-u2", grounding_status="unverified_claim", grounding_validity=0.6)
    with pytest.raises(ValidationError):
        make_claim("bad-i", grounding_status="invalid_grounding", grounding_validity=0.1)
    with pytest.raises(ValidationError):
        make_claim("bad-conf", confidence=1.1)
    with pytest.raises(ValidationError):
        make_claim("bad-conf2", confidence=-0.1)
    with pytest.raises(ValidationError):
        make_claim("bad-conf3", confidence=True)
    with pytest.raises(ValidationError):
        make_claim("bad-type", claim_type="fact")
    with pytest.raises(ValidationError):
        make_claim("bad-extra", probability_of_success=0.9)


def test_pattern_hypothesis_recommendation_contracts_are_separate():
    pattern = make_pattern()
    assert pattern.claim_type == "statistical_pattern"
    assert pattern.pattern_support == 0.72

    with pytest.raises(ValidationError):
        make_pattern(k=11, n=10)
    with pytest.raises(ValidationError):
        make_pattern(n=4, k=2)
    with pytest.raises(ValidationError):
        make_pattern(supporting_channels=1)
    with pytest.raises(ValidationError):
        make_pattern(pattern_support=None)
    insufficient = make_pattern(status="insufficient_data", pattern_support=None, n=3, k=1)
    assert insufficient.status == "insufficient_data"
    assert insufficient.pattern_support is None
    with pytest.raises(ValidationError):
        make_pattern(status="insufficient_data", pattern_support=0.2)
    with pytest.raises(ValidationError):
        make_pattern(feature="audience")

    hypothesis = Hypothesis(
        claim_id="h1",
        claim_type="hypothesis",
        statement="Possible cause",
        evidence_ids=["ev_1"],
        grounding_status="unverified_claim",
        grounding_validity=0.5,
        hypothesis_confidence=0.4,
        alternative_explanations=["Seasonality"],
        pattern_ids=["p1"],
    )
    assert hypothesis.claim_type == "hypothesis"
    with pytest.raises(ValidationError):
        Hypothesis(
            claim_id="h2",
            statement="x",
            grounding_status="unverified_claim",
            grounding_validity=0.5,
            hypothesis_confidence=1.5,
        )
    with pytest.raises(ValidationError):
        Hypothesis(
            claim_id="h3",
            claim_type="observed_fact",  # type: ignore[arg-type]
            statement="x",
            grounding_status="verified",
            grounding_validity=1.0,
        )
    recommendation = Recommendation(
        claim_id="r1",
        statement="Test this",
        evidence_ids=["ev_1"],
        grounding_status="verified",
        grounding_validity=1.0,
        rationale="supported",
    )
    assert recommendation.claim_type == "recommendation"


def test_priority_components_enforce_audience_null_weights_and_required_criteria():
    components = PriorityComponents(
        pattern_alignment=66.67,
        pattern_quality=79.0,
        originality_differentiation=87.0,
        audience_fit=None,
        evidence_quality=84.0,
        uncertainty_data_gaps=80.0,
        weights_used={
            "pattern_alignment": 0.25 / 0.85,
            "pattern_quality": 0.20 / 0.85,
            "originality_differentiation": 0.20 / 0.85,
            "evidence_quality": 0.10 / 0.85,
            "uncertainty_data_gaps": 0.10 / 0.85,
        },
        criterion_coverage=0.85,
        priority_score=77.96,
        priority_confidence=0.815,
        priority_category="test_first",
        market_context={"opportunity_score": 72.0, "opportunity_category": "high"},
    )
    assert components.audience_fit is None
    assert components.priority_score == 77.96
    assert components.weights_declared["pattern_alignment"] == 0.25

    with pytest.raises(ValidationError, match="audience_fit must be NULL"):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            audience_fit=50,
            priority_score=80,
            priority_category="test_first",
        )
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=None,
            pattern_quality=80,
            originality_differentiation=80,
            priority_score=70,
            priority_category="consider",
        )
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            priority_score=80,
            priority_category="consider",
        )
    with pytest.raises(ValidationError):
        PriorityComponents(weights_declared={"pattern_alignment": 1.0})
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            weights_used={"pattern_alignment": 0.5},
            priority_score=80,
            priority_category="test_first",
        )
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            priority_score=101,
            priority_category="test_first",
        )
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            priority_score=80,
            priority_category="test_first",
            probability_of_success=0.5,  # type: ignore[call-arg]
        )
    insufficient = PriorityComponents(
        pattern_alignment=None,
        pattern_quality=80,
        originality_differentiation=80,
        priority_score=None,
        priority_category="insufficient_data",
    )
    assert insufficient.priority_score is None


def test_multi_source_result_graded_formula_and_contract():
    def result(clusters: int, synthesis: float | None):
        return MultiSourceResult(
            sources=[
                {
                    "pattern_id": f"p{i}",
                    "channel_ids_count": 2,
                    "channel_set_hash": f"h{i}",
                }
                for i in range(clusters)
            ],
            clusters=[
                {"cluster_id": f"cl{i}", "pattern_ids": [f"p{i}"], "channel_ids_count": 2}
                for i in range(clusters)
            ],
            distinct_clusters=clusters,
            multi_source_synthesis=synthesis,
        )

    assert result(1, 0.0).multi_source_target_clusters == 5
    assert result(2, 0.25).multi_source_synthesis == 0.25
    assert result(3, 0.5).multi_source_synthesis == 0.5
    assert result(5, 1.0).multi_source_synthesis == 1.0
    with pytest.raises(ValidationError):
        result(2, 1.0)
    with pytest.raises(ValidationError):
        result(3, 0.25)
    empty = MultiSourceResult(sources=[], distinct_clusters=None, multi_source_synthesis=None)
    assert empty.multi_source_synthesis is None
    with pytest.raises(ValidationError):
        MultiSourceResult(sources=[], multi_source_synthesis=0.5)
    with pytest.raises(ValidationError):
        MultiSourceResult(
            thresholds={"same_jaccard": 1.5, "same_containment": 0.6}
        )
    with pytest.raises(ValidationError):
        MultiSourceResult(
            sources=[{"pattern_id": "p1", "channel_ids_count": 2, "channel_set_hash": "h1"}],
            clusters=[{"cluster_id": "c1", "pattern_ids": ["p1"], "channel_ids_count": 2}],
            distinct_clusters=1,
            multi_source_target_clusters=1,
            multi_source_synthesis=0.0,
        )


def test_budget_reservation_states_and_decimal_money():
    reserved = BudgetReservation(
        budget_day="2026-01-01",
        provider="local",
        model="m",
        request_hash="q" * 64,
        reserved_at="2026-01-01T12:00:00Z",
        expires_at="2026-01-01T12:02:00Z",
        reserved_requests=1,
        reserved_input_tokens=100,
        reserved_output_tokens=200,
        reserved_cost=Decimal("0.123456"),
    )
    assert reserved.status == "reserved"
    assert reserved.reserved_cost == Decimal("0.123456")
    assert isinstance(reserved.reserved_cost, Decimal)
    assert reserved.actual_requests is None
    assert reserved.outcome_unknown is False

    expired = BudgetReservation(
        budget_day="2026-01-01",
        provider="local",
        model="m",
        request_hash="q" * 64,
        reserved_at=AS_OF,
        expires_at=AS_OF + timedelta(minutes=2),
        status="expired_consumed",
        reserved_input_tokens=100,
        reserved_output_tokens=200,
        reserved_cost=Decimal("0.123456"),
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        actual_cost=Decimal("0.123456"),
        outcome_unknown=True,
        reconciliation_pending=True,
    )
    assert expired.status == "expired_consumed"

    completed = BudgetReservation(
        budget_day="2026-01-01",
        provider="local",
        model="m",
        request_hash="q" * 64,
        reserved_at=AS_OF,
        expires_at=AS_OF + timedelta(minutes=2),
        status="completed",
        reserved_input_tokens=100,
        reserved_output_tokens=200,
        actual_requests=1,
        actual_input_tokens=150,
        actual_output_tokens=200,
        reservation_overrun=True,
        overrun_input_tokens=50,
    )
    assert completed.overrun_input_tokens == 50

    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF + timedelta(minutes=2),
            status="expired_consumed",
            reserved_input_tokens=100,
            reserved_output_tokens=200,
            actual_requests=1,
            actual_input_tokens=90,
            actual_output_tokens=200,
            outcome_unknown=True,
            reconciliation_pending=True,
        )
    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF + timedelta(minutes=2),
            status="completed",
            actual_requests=1,
            actual_input_tokens=0,
            actual_output_tokens=0,
            outcome_unknown=True,
        )
    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-1-1",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF,
        )
    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF - timedelta(seconds=1),
        )
    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF,
            reserved_cost=-1,
        )
    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF,
            reserved_cost=1.5,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF,
            reserved_cost="0.1234567",
        )
    with pytest.raises(ValidationError):
        BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q",
            reserved_at=AS_OF,
            expires_at=AS_OF,
            reservation_overrun=True,
        )


def test_budget_usage_decimal_and_bounds():
    usage = BudgetUsage(
        budget_day="2026-01-01",
        requests_used=2,
        input_tokens_used=300,
        output_tokens_used=100,
        cost_used=Decimal("0.500000"),
        cost_currency="USD",
        active_reserved_entries=1,
        expired_consumed_entries=1,
    )
    assert usage.cost_used == Decimal("0.5")
    assert BudgetUsage(budget_day="2026-01-02", cost_used=None).cost_used is None
    with pytest.raises(ValidationError):
        BudgetUsage(budget_day="2026-01-01", requests_used=-1)
    with pytest.raises(ValidationError):
        BudgetUsage(budget_day="2026/01/01")


def test_concept_contract_observable_links_and_review_statuses():
    concept = Concept(
        concept_key="a" * 64,
        concept_language="ru",
        name="Новая концепция",
        format_description="Короткий образовательный формат",
        core_mechanic="Объяснение через контрастный пример",
        target_audience={"segment": "студенты", "need": "быстро понять тему"},
        elements_from_observed_patterns=[
            {"element": "format", "pattern_id": "p1", "role": "primary"},
            {"element": "duration", "pattern_id": "p2", "role": "secondary"},
        ],
        unverifiable_pattern_elements=[
            {"element": "audience", "reason": "unverifiable_from_metadata"}
        ],
        production_method={"status": "unknown"},
        similarity_warning=SimilarityWarning(flagged=False, corpus_size=5),
    )
    assert concept.production_method.status == "unknown"
    assert concept.manual_review_status == "unreviewed"
    assert concept.similarity_warning is not None
    assert concept.similarity_warning.flagged is False

    with pytest.raises(ValidationError):
        Concept(
            concept_key="k",
            concept_language="ru",
            name="x",
            format_description="f",
            core_mechanic="m",
            elements_from_observed_patterns=[{"element": "audience", "pattern_id": "p"}],
        )
    with pytest.raises(ValidationError):
        Concept(
            concept_key="k",
            concept_language="ru",
            name="x",
            format_description="f",
            core_mechanic="m",
            manual_review_status="published",
        )
    for status in ("unreviewed", "needs_review", "approved", "rejected"):
        accepted = Concept(
            concept_key="k",
            concept_language="ru",
            name="x",
            format_description="f",
            core_mechanic="m",
            manual_review_status=status,
        )
        assert accepted.manual_review_status == status
    with pytest.raises(ValidationError):
        SimilarityWarning(flagged=True, requires_manual_review=False)
    with pytest.raises(ValidationError):
        Concept(
            concept_key="k",
            concept_language="ru",
            name="x",
            format_description="f",
            core_mechanic="m",
            estimated_duration={"min_seconds": 100, "max_seconds": 50},
        )
    with pytest.raises(ValidationError):
        Concept(
            concept_key="k",
            concept_language="ru",
            name="x",
            format_description="f",
            core_mechanic="m",
            priority_components={
                "pattern_alignment": 80,
                "pattern_quality": 80,
                "originality_differentiation": 80,
                "audience_fit": 70,
                "priority_score": 80,
                "priority_category": "test_first",
            },
        )


def test_analysis_result_grounding_and_projection_contract():
    verified = make_claim("c1", grounding_status="verified")
    unverified = make_claim(
        "c2", claim_type="hypothesis", grounding_status="unverified_claim", statement="h"
    )
    invalid = make_claim(
        "c3",
        claim_type="statistical_pattern",
        grounding_status="invalid_grounding",
        statement="bad pattern",
    )
    result = make_analysis_result(
        [verified, unverified, invalid],
        observed_facts=[verified],
        hypotheses=[
            Hypothesis(
                claim_id="c2",
                statement="h",
                evidence_ids=["ev_1"],
                confidence=0.5,
                grounding_status="unverified_claim",
                grounding_validity=0.5,
            )
        ],
        rejected_claims=[
            {
                "claim_id": "c3",
                "claim_type": "statistical_pattern",
                "grounding_status": "invalid_grounding",
                "reason": "numeric_mismatch",
            }
        ],
    )
    assert result.confidence.grounding_validity.value == pytest.approx(0.5)
    assert result.confidence.grounding_validity.total_claims == 3
    assert result.confidence.grounding_validity.verified_claims == 1
    assert result.confidence.grounding_validity.unverified_claims == 1
    assert result.confidence.grounding_validity.invalid_claims == 1
    assert [claim.claim_id for claim in result.observed_facts] == ["c1"]
    assert result.validation["grounding"]["rejected_claims"][0]["claim_id"] == "c3"

    # Invalid claim cannot be shown as confirmed observed_fact/statistical_pattern.
    with pytest.raises(ValidationError):
        make_analysis_result([invalid], observed_facts=[invalid])
    with pytest.raises(ValidationError):
        pattern = make_pattern("p1", grounding_status="invalid_grounding", grounding_validity=0.0)
        make_analysis_result([pattern], statistical_patterns=[pattern])

    # Projections must reference a matching claim in claims.
    with pytest.raises(ValidationError):
        make_analysis_result([verified], observed_facts=[make_claim("missing")])
    with pytest.raises(ValidationError):
        make_analysis_result([verified], hypotheses=[Hypothesis(
            claim_id="c1", statement="wrong type",
            grounding_status="verified", grounding_validity=1.0,
        )])

    # rejected_claims must reference an invalid claim present in claims.
    with pytest.raises(ValidationError):
        make_analysis_result(
            [verified],
            rejected_claims=[{"claim_id": "c1", "reason": "not invalid"}],
        )
    with pytest.raises(ValidationError):
        make_analysis_result(
            [verified],
            rejected_claims=[{"claim_id": "absent", "reason": "missing"}],
        )

    # Mean grounding validity must include invalid claims (cannot be artificially inflated).
    with pytest.raises(ValidationError):
        AnalysisResult(
            **{
                **result.model_dump(),
                "claims": [verified.model_dump(), unverified.model_dump(), invalid.model_dump()],
                "observed_facts": [verified.model_dump()],
                "hypotheses": [
                    {
                        "claim_id": "c2",
                        "claim_type": "hypothesis",
                        "statement": "h",
                        "grounding_status": "unverified_claim",
                        "grounding_validity": 0.5,
                    }
                ],
                "confidence": {
                    "evidence_confidence": {"value": 0.8},
                    "pattern_support": {"value": 0.7},
                    "grounding_validity": {
                        "value": 0.75,
                        "qualitative": "high",
                        "total_claims": 3,
                        "verified_claims": 1,
                        "unverified_claims": 1,
                        "invalid_claims": 1,
                    },
                    "summary_qualitative": "high",
                },
                "validation": result.validation,
            }
        )

    # Empty claims -> grounding validity must be NULL with zero counts.
    empty = make_analysis_result([])
    assert empty.confidence.grounding_validity.value is None
    assert empty.confidence.grounding_validity.total_claims == 0
    with pytest.raises(ValidationError):
        AnalysisResult(
            **{
                **empty.model_dump(),
                "confidence": {
                    "grounding_validity": {"value": 0.0, "total_claims": 0}
                },
            }
        )
    with pytest.raises(ValidationError):
        make_analysis_result(
            [verified],
            statistical_patterns=[
                StatisticalPattern(
                    claim_id="c1",
                    statement="wrong type",
                    grounding_status="verified",
                    grounding_validity=1.0,
                    pattern_id="p",
                    feature="format",
                    description="d",
                    n=5,
                    k=3,
                    supporting_channels=2,
                    pattern_support=0.5,
                )
            ],
        )
