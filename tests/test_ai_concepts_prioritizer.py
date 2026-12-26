from __future__ import annotations

import json
from datetime import timedelta

import pytest
from pydantic import ValidationError

from discovery.ai import (
    AnalysisTarget,
    AudienceHypothesis,
    Concept,
    ConceptGenerator,
    DifferentiationAxis,
    EvidenceBundle,
    EvidenceReference,
    IdeaPrioritizer,
    MetadataIntelligence,
    OriginalityGuard,
    ProductionMethod,
    StatisticalPattern,
    analyze_metadata,
    guard_originality,
    merge_evidence,
    ngram_containment,
    ngram_jaccard,
    normalize_for_similarity,
    prioritize_concept,
)
from tests.test_ai_evidence_metadata import AS_OF, make_manual_bundle, sample


def _confirmed_pattern(pattern_id="pattern_1", support=0.72, feature="format"):
    return StatisticalPattern(
        claim_id=f"claim_{pattern_id}",
        statement="Pattern statement",
        evidence_ids=["pattern_metric"],
        grounding_status="verified",
        grounding_validity=1.0,
        pattern_id=pattern_id,
        feature=feature,
        description=f"Observed metadata feature {feature}=shorts: 5/6 success",
        status="confirmed",
        n=10,
        k=6,
        supporting_channels=3,
        supporting_channel_ids=["c1", "c2", "c3"],
        supporting_video_ids=["v1"],
        group_rate=0.6,
        baseline_rate=0.3,
        lift=2.0,
        pattern_support=support,
    )


def _concept_with_link(
    pattern_id="pattern_1",
    *,
    warning=True,
    corpus_size=5,
    flagged=False,
    element="format",
    role="primary",
):
    from discovery.ai.contracts import SimilarityWarning

    return Concept(
        concept_key="k" * 64,
        concept_language="en",
        name="New Classroom Decision Guide",
        target_audience=AudienceHypothesis(
            segment="Hypothesis audience",
            status="llm_hypothesis_not_measured",
        ),
        format_description="Original long-form decision guide.",
        core_mechanic="Compare two workflows with a new example.",
        production_method=ProductionMethod(status="unknown"),
        differentiation="New example and decision framework.",
        differentiation_axes=[
            DifferentiationAxis(axis="perspective", description="Decision framework")
        ],
        elements_from_observed_patterns=[
            {
                "element": element,
                "pattern_id": pattern_id,
                "role": role,
                "validation": "valid",
            }
        ]
        if pattern_id
        else [],
        similarity_warning=SimilarityWarning(
            flagged=flagged,
            requires_manual_review=flagged,
            corpus_size=corpus_size,
            threshold=0.30,
            matches=[],
        )
        if warning
        else None,
    )


def test_originality_guard_normalization_ngrams_thresholds_and_min_corpus():
    assert normalize_for_similarity("ＡＩ   Tools") == "ai tools"
    assert ngram_jaccard("AI tools for teachers", "ai tools for teachers") == 1.0
    assert ngram_containment("AI tools", "AI tools for teachers") == 1.0
    guard = OriginalityGuard(threshold=0.30, min_corpus_size=5)
    titles = [
        {"video_id": f"v{i}", "title": f"Completely different topic number {i} here"}
        for i in range(5)
    ]
    insufficient = guard.check("AI tools for teachers", source_titles=titles[:2])
    assert insufficient.flagged is False
    assert insufficient.corpus_size == 2
    assert any("insufficient_corpus_size" in note for note in insufficient.notes)
    warning = guard.check(
        "AI tools for teachers",
        source_titles=titles + [{"video_id": "dup", "title": "AI Tools for Teachers"}],
    )
    assert warning.flagged is True
    assert warning.requires_manual_review is True
    assert warning.matches
    assert warning.matches[0].source_video_id == "dup"
    assert warning.matches[0].overlap_ratio == pytest.approx(1.0)
    assert warning.corpus_hash and warning.warning_hash
    assert any("does not guarantee" in note for note in warning.notes)
    # Fullwidth/casefold variants match too.
    fullwidth = guard.check(
        "ＡＩ　ＴＯＯＬＳ　ＦＯＲ　ＴＥＡＣＨＥＲＳ",
        source_titles=titles + [{"video_id": "dup", "title": "ai tools for teachers"}],
    )
    assert fullwidth.flagged is True
    # Existing saved concepts participate in the corpus.
    existing = [
        {"concept_key": f"k{i}", "name": f"Unrelated concept {i}", "format_description": "x"}
        for i in range(3)
    ]
    existing_warning = guard.check(
        "AI tools for teachers",
        source_titles=titles,
        existing_concepts=existing,
    )
    assert existing_warning.corpus_size == 8
    assert existing_warning.flagged is False
    # Configurable threshold changes matching.
    strict = OriginalityGuard(threshold=1.0, min_corpus_size=5)
    assert strict.check("AI tools for teachers", source_titles=titles).flagged is False


def test_deterministic_concept_generator_fields_constraints_and_insufficient_data():
    video_samples = [
        sample(
            f"v{i}",
            f"c{i % 3}",
            title=f"How to use tools in classroom lesson {i}",
            format="shorts",
            duration=45,
            success_flags={"outlier": i < 4, "rapid_growth": False},
        )
        for i in range(6)
    ]
    bundle = make_manual_bundle(video_samples)
    metadata = MetadataIntelligence().analyze(bundle)
    bundle = merge_evidence(bundle, metadata.evidence)
    generator = ConceptGenerator(originality_threshold=0.30, originality_min_corpus=5, max_concepts=2)
    concepts = generator.generate(bundle, metadata, language="en", max_concepts=2)
    assert concepts
    for concept in concepts:
        dumped = concept.model_dump()
        for forbidden in (
            "expected_views",
            "expected_revenue",
            "probability_of_success",
            "production_cost",
        ):
            assert forbidden not in dumped
        assert concept.target_audience is not None
        assert concept.target_audience.status == "llm_hypothesis_not_measured"
        assert concept.production_method.status == "unknown"
        assert concept.production_method.description is None
        assert concept.production_method.confidence is None
        assert concept.content_dependencies
        assert concept.differentiation_axes
        assert concept.risks
        assert concept.similarity_warning is not None
        assert concept.priority_components is not None
        assert concept.priority_components.audience_fit is None
        assert any(
            item.element == "mechanic"
            for item in concept.unverifiable_pattern_elements
        )
        assert all(
            link.validation == "valid"
            for link in concept.elements_from_observed_patterns
        )
        assert concept.concept_key and len(concept.concept_key) == 64

    # Insufficient data -> concept exists with NULL priority_score and insufficient_data.
    small_bundle = make_manual_bundle(video_samples[:2])
    small_metadata = analyze_metadata(small_bundle)
    insufficient_concepts = ConceptGenerator().generate(
        small_bundle, small_metadata, language="en", max_concepts=1
    )
    assert insufficient_concepts
    priority = insufficient_concepts[0].priority_components
    assert priority is not None
    assert priority.priority_score is None
    assert priority.priority_category == "insufficient_data"
    assert priority.audience_fit is None
    assert not insufficient_concepts[0].elements_from_observed_patterns


def test_llm_concepts_cannot_bypass_validation_or_scoring():
    video_samples = [
        sample(
            f"v{i}",
            f"c{i % 3}",
            title=f"Practical classroom idea {i}",
            format="shorts",
            duration=45,
            success_flags={"outlier": i < 4, "rapid_growth": False},
        )
        for i in range(6)
    ]
    bundle = make_manual_bundle(video_samples)
    metadata = MetadataIntelligence().analyze(bundle)
    bundle = merge_evidence(bundle, metadata.evidence)
    confirmed = [pattern for pattern in metadata.patterns if pattern.status == "confirmed"]
    assert confirmed
    format_pattern = next(
        pattern for pattern in confirmed if pattern.feature == "format"
    )
    pattern_id = format_pattern.pattern_id
    generator = ConceptGenerator()
    payload = {
        "concepts": [
            {
                "name": "Banned expected views concept",
                "format_description": "x",
                "core_mechanic": "y",
                "expected_views": 1000000,
            },
            {
                "name": "Validated Original Concept",
                "format_description": "A fresh practical format.",
                "core_mechanic": "New contrasting example.",
                "target_audience": {"segment": "Hypothetical teachers"},
                "production_method": {"status": "hypothesis", "description": "AI generated"},
                "priority_components": {
                    "pattern_alignment": 100,
                    "pattern_quality": 100,
                    "originality_differentiation": 100,
                    "priority_score": 100,
                    "priority_category": "test_first",
                },
                "elements_from_observed_patterns": [
                    {"element": "format", "pattern_id": pattern_id, "role": "primary"},
                    {"element": "format", "pattern_id": "missing_pattern", "role": "secondary"},
                ],
                "supporting_evidence": ["fake_evidence"],
                "hypothesis_elements": ["Audience is a hypothesis."],
                "risks": ["Risk."],
                "content_dependencies": ["transcript", "invalid_dependency"],
            },
        ]
    }
    concepts = generator.concepts_from_llm_payload(
        payload,
        bundle=bundle,
        metadata_result=metadata,
        patterns=metadata.patterns,
        language="en",
        max_concepts=5,
    )
    assert len(concepts) == 1
    concept = concepts[0]
    assert concept.name == "Validated Original Concept"
    # production_method is forced unknown, audience is a hypothesis, priority is recomputed.
    assert concept.production_method.status == "unknown"
    assert concept.target_audience.status == "llm_hypothesis_not_measured"
    assert concept.priority_components is not None
    assert concept.priority_components.priority_score != 100.0
    assert concept.priority_components.audience_fit is None
    assert "fake_evidence" not in concept.supporting_evidence
    assert concept.content_dependencies == ["transcript"]
    links = {link.pattern_id: link for link in concept.elements_from_observed_patterns}
    assert links[pattern_id].validation == "valid"
    assert links["missing_pattern"].validation == "invalid_ref"
    # Valid link's pattern evidence is kept as provenance.
    assert any(
        evidence_id in concept.supporting_evidence
        for evidence_id in format_pattern.evidence_ids
    )


def test_idea_prioritizer_required_missing_normalization_categories_and_market_context():
    pattern = _confirmed_pattern()
    concept = _concept_with_link()
    components = prioritize_concept(
        concept,
        [pattern],
        evidence_confidence=0.8,
        grounding_validity=0.9,
        data_completeness={
            "metadata_coverage": 1.0,
            "video_stats_coverage": 1.0,
            "analytics_metric_coverage": 1.0,
            "channel_snapshot_coverage": 1.0,
            "channel_metadata_coverage": 1.0,
        },
        market_context={
            "opportunity_score": 70.0,
            "opportunity_category": "high",
        },
    )
    assert components.audience_fit is None
    assert components.pattern_alignment == pytest.approx(72.0)
    assert components.pattern_quality == pytest.approx(72.0)
    assert components.originality_differentiation == pytest.approx(100.0)
    assert components.evidence_quality == pytest.approx(80.0)
    assert components.uncertainty_data_gaps == pytest.approx(100.0)
    assert components.criterion_coverage == pytest.approx(0.85)
    assert sum(components.weights_used.values()) == pytest.approx(1.0)
    expected_score = (
        0.25 * 72 + 0.20 * 72 + 0.20 * 100 + 0.10 * 80 + 0.10 * 100
    ) / 0.85
    assert components.priority_score == pytest.approx(round(expected_score, 4))
    assert components.priority_category == "test_first"
    expected_confidence = (
        0.30 * 0.8 + 0.25 * 0.72 + 0.25 * 0.9 + 0.20 * 0.85
    )
    assert components.priority_confidence == pytest.approx(expected_confidence)
    assert components.market_context == {
        "opportunity_score": 70.0,
        "opportunity_category": "high",
    }
    # Opportunity Score must not change priority score.
    low_market = prioritize_concept(
        concept,
        [pattern],
        evidence_confidence=0.8,
        grounding_validity=0.9,
        data_completeness={
            "metadata_coverage": 1.0,
            "video_stats_coverage": 1.0,
            "analytics_metric_coverage": 1.0,
            "channel_snapshot_coverage": 1.0,
            "channel_metadata_coverage": 1.0,
        },
        market_context={"opportunity_score": 0.0, "opportunity_category": "low"},
    )
    assert low_market.priority_score == pytest.approx(components.priority_score)

    # Optional components missing -> normalized available weights and reduced coverage.
    missing_optional = prioritize_concept(
        concept,
        [pattern],
        evidence_confidence=None,
        grounding_validity=0.9,
        data_completeness=None,
    )
    assert missing_optional.evidence_quality is None
    assert missing_optional.uncertainty_data_gaps is None
    assert missing_optional.criterion_coverage == pytest.approx(0.65)
    assert set(missing_optional.weights_used) == {
        "pattern_alignment",
        "pattern_quality",
        "originality_differentiation",
    }
    assert missing_optional.priority_score == pytest.approx(
        round((0.25 * 72 + 0.20 * 72 + 0.20 * 100) / 0.65, 4)
    )

    # Required component missing -> NULL score, insufficient_data, no zero substitution.
    for missing_required in (
        _concept_with_link(pattern_id=None),  # no links -> alignment/quality NULL
        _concept_with_link(warning=False),  # originality NULL
        _concept_with_link(corpus_size=4),  # below minimum corpus -> originality NULL
    ):
        result = prioritize_concept(
            missing_required,
            [pattern],
            evidence_confidence=0.8,
            grounding_validity=0.9,
        )
        assert result.priority_score is None
        assert result.priority_category == "insufficient_data"
        assert result.weights_used == {}
        assert result.audience_fit is None

    # Category thresholds via direct component contract.
    from discovery.ai import PriorityComponents

    assert PriorityComponents(
        pattern_alignment=75,
        pattern_quality=75,
        originality_differentiation=75,
        priority_score=75,
        priority_category="test_first",
    ).priority_category == "test_first"
    assert PriorityComponents(
        pattern_alignment=50,
        pattern_quality=50,
        originality_differentiation=50,
        priority_score=50,
        priority_category="consider",
    ).priority_category == "consider"
    assert PriorityComponents(
        pattern_alignment=49.999,
        pattern_quality=50,
        originality_differentiation=50,
        priority_score=49.999,
        priority_category="deprioritize",
    ).priority_category == "deprioritize"
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=50,
            pattern_quality=50,
            originality_differentiation=50,
            priority_score=50,
            priority_category="test_first",
        )
