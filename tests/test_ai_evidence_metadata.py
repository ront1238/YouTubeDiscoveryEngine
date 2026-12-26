from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from discovery.ai import (
    AnalysisTarget,
    Claim,
    EvidenceBuilder,
    EvidenceBundle,
    EvidenceReference,
    GroundingEngine,
    Hypothesis,
    MetadataIntelligence,
    MultiSourcePatternDiscovery,
    StatisticalPattern,
    analyze_metadata,
    build_grounding_confidence,
    compute_evidence_confidence,
    compute_grounding_validity,
    compute_hypothesis_confidence,
    compute_pattern_support,
    compute_priority_confidence,
    explain_trend,
)
from discovery.database import (
    ChannelMetadataSnapshot,
    ChannelSnapshot,
    OpportunityRun,
    Trend,
    TrendGroupVideo,
    TrendRun,
    Video,
    VideoMetadataSnapshot,
    VideoSnapshot,
)
from tests.ai_helpers import AS_OF, seed_pipeline_dataset


def make_manual_bundle(
    video_samples,
    *,
    evidence=None,
    channel_samples=None,
    opportunity=None,
    as_of=AS_OF,
    data_freshness=None,
    data_completeness=None,
):
    return EvidenceBundle(
        target=AnalysisTarget(type="trend", id="1", key="trend-key", label="Topic"),
        as_of=as_of,
        calculated_at=as_of + timedelta(minutes=1),
        evidence=evidence or [
            EvidenceReference(
                evidence_id="trend_summary",
                evidence_type="trend_summary",
                source="test",
                value={"trend_id": 1},
            )
        ],
        evidence_fingerprint="f" * 64,
        video_ids=sorted(str(sample["video_id"]) for sample in video_samples),
        video_samples=list(video_samples),
        channel_samples=list(channel_samples or []),
        opportunity=opportunity,
        data_freshness=data_freshness or {},
        data_completeness=data_completeness or {},
    )


def sample(video_id, channel_id, *, title, format="long_form", duration=600,
           language="en", category="27", published_at=None, success_flags=None):
    flags = success_flags or {}
    return {
        "video_id": video_id,
        "channel_id": channel_id,
        "title": title,
        "format": format,
        "duration_seconds": duration,
        "language": language,
        "category_id": category,
        "published_at": published_at or (AS_OF - timedelta(days=2)).isoformat(),
        "outlier": flags.get("outlier"),
        "rapid_growth": flags.get("rapid_growth"),
        "data_confidence": flags.get("data_confidence", 0.7),
        "views_per_day": flags.get("views_per_day", 100.0),
        "latest_views": flags.get("latest_views", 1000),
        "accelerating": None,
        "outlier_score": None,
        "video_snapshot_ids": flags.get("snapshot_ids", [1]),
        "metadata_snapshot_id": flags.get("metadata_snapshot_id", 1),
    }


def test_evidence_builder_is_strictly_bounded_by_as_of_null_safe_and_fingerprinted(
    repository, clock
):
    trend_result, _ = seed_pipeline_dataset(repository, clock)
    trend_id = int(trend_result.rows[0]["id"])
    builder = EvidenceBuilder(repository, clock=clock)

    # A requested as_of earlier than the stored trend run cannot be used.
    with pytest.raises(ValueError):
        builder.build_trend(trend_id, as_of=AS_OF - timedelta(seconds=1))

    future_metadata_id = None
    future_video_snapshot_id = None
    future_channel_snapshot_id = None
    future_opportunity_run_id = None
    future_opportunity_run_key = "f" * 64
    with repository.db.session() as session:
        existing_member = session.scalar(
            select(TrendGroupVideo).where(TrendGroupVideo.trend_id == trend_id)
        )
        assert existing_member is not None
        future_at = AS_OF + timedelta(hours=2)
        leak_metadata = VideoMetadataSnapshot(
            video_id=existing_member.video_id,
            captured_at=future_at,
            format="shorts",
            format_is_estimate=False,
            title="FUTURE LEAK TITLE",
            channel_id=existing_member.channel_id,
        )
        leak_snapshot = VideoSnapshot(
            video_id=existing_member.video_id,
            captured_at=future_at,
            view_count=999_999_999,
        )
        leak_channel_snapshot = ChannelSnapshot(
            channel_id=existing_member.channel_id,
            captured_at=future_at,
            subscriber_count=123456789,
            total_views=999999999,
            video_count=999,
        )
        leak_opportunity_run = OpportunityRun(
            run_key=future_opportunity_run_key,
            calculated_at=future_at,
            as_of=future_at,
            algorithm_version="stage5-opportunities-v1",
            input_fingerprint="i" * 64,
            status="completed",
        )
        session.add_all(
            [
                leak_metadata,
                leak_snapshot,
                leak_channel_snapshot,
                leak_opportunity_run,
            ]
        )
        session.flush()
        future_metadata_id = int(leak_metadata.id)
        future_video_snapshot_id = int(leak_snapshot.id)
        future_channel_snapshot_id = int(leak_channel_snapshot.id)
        future_opportunity_run_id = int(leak_opportunity_run.id)

    bundle = builder.build_trend(trend_id, as_of=AS_OF)
    assert bundle.as_of == AS_OF
    assert future_metadata_id not in bundle.metadata_snapshot_ids
    assert future_video_snapshot_id not in bundle.video_snapshot_ids
    assert future_channel_snapshot_id not in bundle.channel_snapshot_ids
    assert all(
        sample["title"] != "FUTURE LEAK TITLE" for sample in bundle.video_samples
    )
    assert all(sample["latest_views"] != 999_999_999 for sample in bundle.video_samples)
    assert all(
        channel.get("subscriber_count") != 123456789
        for channel in bundle.channel_samples
    )
    if bundle.opportunity is not None:
        assert bundle.opportunity.get("opportunity_run_id") != future_opportunity_run_id
    # Required completeness/freshness/independent/source fields.
    assert bundle.data_completeness["video_count"] == len(bundle.video_samples)
    assert "video_snapshots" in bundle.data_freshness
    assert bundle.independent_channels
    assert bundle.evidence_fingerprint
    ids = [reference.evidence_id for reference in bundle.evidence]
    assert len(ids) == len(set(ids))
    assert all(reference.source for reference in bundle.evidence)
    assert "video_metadata_snapshots" in bundle.statistics_sources
    assert any("descriptions" in item for item in bundle.limitations)

    same = builder.build_trend(trend_id, as_of=AS_OF)
    assert same.evidence_fingerprint == bundle.evidence_fingerprint
    clock.advance(hours=3)
    later = builder.build_trend(trend_id, as_of=AS_OF + timedelta(hours=3))
    assert later.evidence_fingerprint != bundle.evidence_fingerprint
    # Future snapshot is now historic relative to the later as_of and included.
    assert future_video_snapshot_id in later.video_snapshot_ids

    # Opportunity target with as_of earlier than opportunity run is rejected.
    with repository.db.session() as session:
        opp_run = session.scalar(select(OpportunityRun).limit(1))
    assert opp_run is not None
    with pytest.raises(ValueError):
        builder.build_opportunity(
            1, as_of=opp_run.as_of - timedelta(seconds=1)
        )


def test_evidence_builder_missing_metadata_reports_limitation_without_null_zero(
    repository, clock
):
    trend_result, _ = seed_pipeline_dataset(repository, clock)
    trend_id = int(trend_result.rows[0]["id"])
    with repository.db.session() as session:
        member = session.scalar(
            select(TrendGroupVideo).where(TrendGroupVideo.trend_id == trend_id)
        )
        assert member is not None
        # Build a trend member referencing a video without any metadata snapshot.
        session.add(
            Video(
                video_id="missing_meta_video",
                channel_id=member.channel_id,
                title="Current title must not leak",
                published_at=AS_OF - timedelta(days=1),
                duration_seconds=None,
                format="unknown",
            )
        )
        session.add(
            TrendGroupVideo(
                trend_id=trend_id,
                video_id="missing_meta_video",
                channel_id=member.channel_id,
                title="Historical member title",
                published_at=AS_OF - timedelta(days=1),
                format="unknown",
                metadata_snapshot_id=None,
                latest_views=None,
                data_confidence=None,
            )
        )
    bundle = EvidenceBuilder(repository, clock=clock).build_trend(trend_id, as_of=AS_OF)
    missing = [
        sample for sample in bundle.video_samples if sample["video_id"] == "missing_meta_video"
    ]
    assert len(missing) == 1
    assert missing[0]["duration_seconds"] is None
    assert missing[0]["latest_views"] is None
    assert missing[0]["data_confidence"] is None
    assert missing[0]["title"] == "Historical member title"
    assert any("Historical metadata snapshot missing" in item for item in bundle.limitations)
    assert "partial_video_metadata_snapshots" in bundle.data_completeness["missing"]


def test_metadata_intelligence_pattern_gates_title_video_and_channel_analysis():
    # Sufficient sample: 8 videos across 3 channels, 6 shorts (4 successes).
    video_samples = []
    channels = ["c1", "c2", "c3"]
    for index in range(8):
        video_samples.append(
            sample(
                f"v{index}",
                channels[index % 3],
                title=[
                    "Why this works?",
                    "How to build a simple habit",
                    "5 Tips for better notes",
                    "The amazing secret method!!",
                    "Plain title about learning",
                    "Another plain title",
                    "Long form guide one",
                    "Long form guide two",
                ][index],
                format="shorts" if index < 6 else "long_form",
                duration=45 if index < 6 else 900,
                language="en" if index % 2 == 0 else "ru",
                category="27",
                success_flags={"outlier": index < 4, "rapid_growth": False},
            )
        )
    result = analyze_metadata(make_manual_bundle(video_samples))
    assert result.audience_fit is None
    assert result.title_metrics["known_count"] == 8
    assert "question" in result.title_metrics["angle_distribution"]
    assert "how_to" in result.title_metrics["angle_distribution"]
    assert "list_number" in result.title_metrics["angle_distribution"]
    assert "emotional" in result.title_metrics["angle_distribution"]
    assert result.video_metrics["shorts_count"] == 6
    assert result.video_metrics["long_form_count"] == 2
    assert result.video_metrics["duration_distribution"]["under_one_minute"] == 6
    assert result.channel_metrics["independent_channels"] == 3
    assert result.channel_metrics["repeat_success_channels"] == ["c1"]
    assert result.unverifiable_attributes
    assert any(
        item["attribute"] == "production_process"
        for item in result.unverifiable_attributes
    )
    assert any("cannot establish plot" in item for item in result.limitations)
    confirmed = [pattern for pattern in result.patterns if pattern.status == "confirmed"]
    insufficient = [
        pattern for pattern in result.patterns if pattern.status == "insufficient_data"
    ]
    assert confirmed
    assert all(pattern.n >= 5 for pattern in confirmed)
    assert all(pattern.supporting_channels >= 2 for pattern in confirmed)
    assert all(pattern.pattern_support is not None for pattern in confirmed)
    assert all(pattern.pattern_support is None for pattern in insufficient)
    shorts = next(
        pattern
        for pattern in confirmed
        if pattern.feature == "format" and "shorts" in pattern.description
    )
    assert shorts.n == 6 and shorts.k == 4 and shorts.supporting_channels == 3
    assert shorts.group_rate == pytest.approx(4 / 6, abs=1e-4)
    assert shorts.baseline_rate == 0.0
    assert shorts.pattern_support is not None

    # One channel only: no confirmed patterns.
    one_channel = [
        sample(
            f"v{i}", "c1", title=f"Video {i}", format="shorts",
            success_flags={"outlier": i < 3, "rapid_growth": False},
        )
        for i in range(6)
    ]
    one_channel_result = analyze_metadata(make_manual_bundle(one_channel))
    assert all(
        pattern.status == "insufficient_data" and pattern.pattern_support is None
        for pattern in one_channel_result.patterns
    )

    # Fewer than 5 samples: no confirmed patterns.
    small = one_channel[:4]
    for index, item in enumerate(small):
        item["channel_id"] = channels[index % 2]
    small_result = analyze_metadata(make_manual_bundle(small))
    assert all(pattern.status == "insufficient_data" for pattern in small_result.patterns)


def test_confidence_system_formulas_normalization_and_caps():
    support = compute_pattern_support(10, 6, 3, effect_strength=0.5)
    assert support.status == "confirmed"
    assert support.value == pytest.approx(
        0.25 * 0.6 + 0.30 * (10 / 20) + 0.25 * 1.0 + 0.20 * 0.5
    )
    normalized = compute_pattern_support(10, 6, 3, effect_strength=None)
    assert normalized.value == pytest.approx(
        (0.25 * 0.6 + 0.30 * 0.5 + 0.25 * 1.0) / 0.80
    )
    assert compute_pattern_support(4, 2, 2).value is None
    assert compute_pattern_support(10, 6, 1).value is None
    assert compute_pattern_support(10, 6, 3, effect_strength=None).status == "confirmed"

    # Stage 5 evidence confidence 0-100 is normalized to 0-1.
    reused = compute_evidence_confidence(opportunity_evidence_confidence=83.19)
    assert reused.value == pytest.approx(0.8319)
    assert reused.source == "opportunity_evidence_confidence"

    samples = [
        sample(
            f"v{i}",
            f"c{i % 2}",
            title=f"Title {i}",
            format="shorts",
            success_flags={"data_confidence": 0.8},
        )
        for i in range(5)
    ]
    bundle = make_manual_bundle(
        samples,
        data_freshness={
            "video_snapshots": {
                "age_hours": 1.0,
                "latest_at": AS_OF.isoformat(),
                "is_stale": False,
            }
        },
    )
    bundle = EvidenceBundle.model_validate(
        {
            **bundle.model_dump(),
            "video_snapshot_ids": [1, 2],
        }
    )
    fallback = compute_evidence_confidence(bundle)
    assert fallback.value is not None
    assert set(fallback.components) == {
        "mean_data_confidence",
        "metric_coverage",
        "metadata_completeness",
        "sample_coverage",
        "freshness",
    }
    assert 0.0 <= fallback.value <= 1.0

    assert compute_grounding_validity([Claim(
        claim_id="a", claim_type="observed_fact", statement="x", grounding_status="verified", grounding_validity=1.0
    ), Claim(claim_id="b", claim_type="observed_fact", statement="y", grounding_status="unverified_claim", grounding_validity=0.5),
       Claim(claim_id="c", claim_type="observed_fact", statement="z", grounding_status="invalid_grounding", grounding_validity=0.0)]) == pytest.approx(0.5)
    grounding = build_grounding_confidence([
        Claim(claim_id="a", claim_type="observed_fact", statement="x", grounding_status="verified", grounding_validity=1.0),
        Claim(claim_id="b", claim_type="observed_fact", statement="y", grounding_status="unverified_claim", grounding_validity=0.5),
        Claim(claim_id="c", claim_type="observed_fact", statement="z", grounding_status="invalid_grounding", grounding_validity=0.0),
    ])
    assert grounding.total_claims == 3
    assert grounding.verified_claims == 1
    assert grounding.unverified_claims == 1
    assert grounding.invalid_claims == 1
    assert grounding.value == pytest.approx(0.5)

    hyp = compute_hypothesis_confidence(0.8, 0.7, 0.5)
    assert hyp.value == pytest.approx(0.40 * 0.8 + 0.35 * 0.7 + 0.25 * 0.5)
    capped = compute_hypothesis_confidence(1.0, 1.0, 0.5)
    assert capped.value == pytest.approx(0.75)
    invalid_ground = compute_hypothesis_confidence(1.0, 1.0, 0.0)
    assert invalid_ground.value == pytest.approx(0.20)

    priority_conf = compute_priority_confidence(0.8, 0.6, 0.9, 0.85)
    assert priority_conf.value == pytest.approx(
        0.30 * 0.8 + 0.25 * 0.6 + 0.25 * 0.9 + 0.20 * 0.85
    )


def test_grounding_engine_rejects_hallucinations_units_and_llm_self_verification():
    evidence = [
        EvidenceReference(
            evidence_id="ev_ratio",
            evidence_type="trend_metric",
            source="Trend.view_growth",
            value={"growth": 0.3},
            unit="views",
        ),
        EvidenceReference(
            evidence_id="ev_views",
            evidence_type="trend_metric",
            source="Trend.view_growth",
            value=0.3,
            unit="views",
        ),
        EvidenceReference(
            evidence_id="ev_pattern",
            evidence_type="pattern_metric",
            source="patterns",
            value={"group_rate": 0.6},
        ),
    ]
    bundle = make_manual_bundle([], evidence=evidence)
    engine = GroundingEngine(bundle)

    def claim(claim_id, statement, evidence_ids, bindings=None, **extra):
        payload = {
            "claim_id": claim_id,
            "claim_type": "observed_fact",
            "statement": statement,
            "evidence_ids": evidence_ids,
            "bindings": bindings or [],
            "grounding_status": "verified",
            "grounding_validity": 1.0,
            **extra,
        }
        return Claim(**payload)

    good = claim(
        "good",
        "Views grew by 30%.",
        ["ev_views"],
        [{"evidence_id": "ev_views", "value": 0.3, "unit": "views"}],
    )
    missing = claim("missing", "Unknown evidence.", ["absent"])
    pattern_type = claim(
        "wrong_type", "Pattern rate is 0.600000.", ["ev_pattern"],
        [{"evidence_id": "ev_pattern", "field": "group_rate", "value": 0.6}],
    )
    numeric_mismatch = claim(
        "num", "Views value is 0.900000.", ["ev_views"],
        [{"evidence_id": "ev_views", "value": 0.3, "unit": "views"}],
    )
    unsupported_number = claim(
        "hallucinated", "Views grew by 77%.", ["ev_views"],
        [{"evidence_id": "ev_views", "value": 0.3, "unit": "views"}],
    )
    semantic_substitution = claim(
        "substitution", "Audience grew by 30%.", ["ev_views"],
        [{"evidence_id": "ev_views", "value": 0.3, "unit": "views"}],
    )
    unit_mismatch = claim(
        "unit", "Views grew by 30%.", ["ev_views"],
        [{"evidence_id": "ev_views", "value": 0.3, "unit": "subscribers"}],
    )
    llm_self_verified = claim(
        "llm_self", "Something about views.", ["ev_views"], []
    )
    outcome = engine.validate_claims(
        [
            good,
            missing,
            pattern_type,
            numeric_mismatch,
            unsupported_number,
            semantic_substitution,
            unit_mismatch,
            llm_self_verified,
        ],
        source="llm",
    )
    by_id = {item.claim_id: item for item in outcome.claims}
    assert len(by_id) == 8  # invalid claims remain in the source list
    # LLM source with explicit full binding matching evidence can be verified
    # by the engine (caller-provided status was ignored).
    assert by_id["good"].grounding_status == "verified"
    deterministic = engine.validate_claims(
        [good, missing, pattern_type, numeric_mismatch, unsupported_number,
         semantic_substitution, unit_mismatch],
        source="deterministic",
    )
    d_by_id = {item.claim_id: item for item in deterministic.claims}
    assert d_by_id["good"].grounding_status == "verified"
    assert d_by_id["good"].grounding_validity == 1.0
    for invalid_id in (
        "missing",
        "wrong_type",
        "num",
        "hallucinated",
        "substitution",
        "unit",
    ):
        assert d_by_id[invalid_id].grounding_status == "invalid_grounding"
        assert d_by_id[invalid_id].grounding_validity == 0.0
    rejected_ids = {item["claim_id"] for item in deterministic.rejected_claims}
    assert {"missing", "substitution", "hallucinated"}.issubset(rejected_ids)
    assert by_id["llm_self"].grounding_status in {"verified", "unverified_claim"}
    # LLM without bindings must not be verified even if input claimed verified.
    llm_unbound = engine.validate_claims([llm_self_verified], source="llm")
    assert llm_unbound.claims[0].grounding_status == "unverified_claim"
    # Hypotheses can never be verified.
    with pytest.raises(Exception):
        Hypothesis(
            claim_id="h", claim_type="hypothesis", statement="x",
            grounding_status="verified", grounding_validity=1.0,
        )


def test_trend_explainer_merges_metadata_evidence_and_keeps_deterministic_fallback(
    repository, clock
):
    trend_result, _ = seed_pipeline_dataset(repository, clock)
    trend_id = int(trend_result.rows[0]["id"])
    bundle = EvidenceBuilder(repository, clock=clock).build_trend(trend_id, as_of=AS_OF)
    metadata = MetadataIntelligence().analyze(bundle)
    multi_source = MultiSourcePatternDiscovery().discover(metadata.patterns)
    result = explain_trend(
        bundle, metadata, multi_source, analysis_id="det-1", as_of=AS_OF,
        calculated_at=bundle.calculated_at, language="en",
    )
    assert result.target.type == "trend"
    assert result.model_metadata["mode"] == "deterministic"
    assert result.model_metadata["llm_used"] is False
    assert result.observed_facts
    assert result.statistical_patterns
    assert result.hypotheses  # alternative explanations remain unverified
    assert all(h.grounding_status == "unverified_claim" for h in result.hypotheses)
    assert result.recommendations
    assert result.limitations
    assert result.evidence_fingerprint
    assert "metadata_summary" in {ref.evidence_id for ref in result.evidence}
    assert "multi_source_summary" in {ref.evidence_id for ref in result.evidence}
    assert result.confidence.grounding_validity.total_claims == len(result.claims)
    assert result.confidence.summary_qualitative in {"low", "medium", "high"}
    # Invalid LLM claim remains in claims but is rejected and not projected.
    invalid_llm_payload = {
        "summary": "Interpretation without new numbers.",
        "hypotheses": [
            {
                "statement": "Audience definitely grew by 42%.",
                "evidence_ids": ["trend_metric_view_growth_score"],
                "pattern_ids": [],
                "alternative_explanations": [],
            }
        ],
        "recommendations": [],
    }
    llm_result = explain_trend(
        bundle, metadata, multi_source, analysis_id="hyb-1", as_of=AS_OF,
        calculated_at=bundle.calculated_at, language="en",
        llm_payload=invalid_llm_payload, llm_source_used=True,
    )
    rejected = llm_result.validation["grounding"]["rejected_claims"]
    assert rejected
    assert any(
        claim.claim_id.startswith("llm_hypothesis_") and
        claim.grounding_status == "invalid_grounding"
        for claim in llm_result.claims
    )
    assert not any(
        hypothesis.claim_id.startswith("llm_hypothesis_")
        for hypothesis in llm_result.hypotheses
    )
    assert llm_result.model_metadata["mode"] == "hybrid"
