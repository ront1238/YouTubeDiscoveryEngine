from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from discovery.ai import (
    AIRequest,
    AnalysisConfidence,
    AnalysisResult,
    AnalysisTarget,
    BudgetReservation,
    BudgetUsage,
    Claim,
    Concept,
    ConfidenceSummary,
    EvidenceBundle,
    EvidenceReference,
    GroundingConfidence,
    Hypothesis,
    MultiSourceResult,
    PriorityComponents,
    Recommendation,
    SimilarityWarning,
    StatisticalPattern,
    STAGE6_TABLES,
    create_database_backup,
    create_stage6_backup,
    discover_multi_source,
    explain_multi_source,
    get_ai_config,
    jaccard_similarity,
    containment_similarity,
    tokenize_text,
    verify_stage6_backup,
)
from discovery.database import Database, Repository
from discovery.database.migrations import upgrade_database
from tests.conftest import MutableClock, sqlite_url

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def _valid_pattern(claim_id="p1", **extra):
    payload = {
        "claim_id": claim_id,
        "statement": "Pattern statement",
        "evidence_ids": ["ev_1"],
        "grounding_status": "verified",
        "grounding_validity": 1.0,
        "pattern_id": "pattern_1",
        "feature": "format",
        "description": "Shorts dominate",
        "status": "confirmed",
        "n": 10,
        "k": 6,
        "supporting_channels": 3,
        "pattern_support": 0.72,
    }
    payload.update(extra)
    return StatisticalPattern(**payload)


def _valid_claim(claim_id="c1", **extra):
    payload = {
        "claim_id": claim_id,
        "claim_type": "observed_fact",
        "statement": "Observed value",
        "evidence_ids": ["ev_1"],
        "grounding_status": "verified",
        "grounding_validity": 1.0,
        "confidence": 0.8,
    }
    payload.update(extra)
    return Claim(**payload)


def test_claims_polymorphic_serialization_json_roundtrip_preserves_specialized_fields():
    generic = _valid_claim("f1")
    pattern = _valid_pattern("p1", group_rate=0.6, baseline_rate=0.3, lift=2.0)
    hypothesis = Hypothesis(
        claim_id="h1",
        statement="Possible cause",
        evidence_ids=["ev_1"],
        grounding_status="unverified_claim",
        grounding_validity=0.5,
        pattern_ids=["p1"],
        hypothesis_confidence=0.47,
        alternative_explanations=["Seasonality"],
    )
    recommendation = Recommendation(
        claim_id="r1",
        statement="Test the pattern",
        evidence_ids=["ev_1"],
        grounding_status="verified",
        grounding_validity=1.0,
        rationale="Supported by evidence",
    )
    claims = [generic, pattern, hypothesis, recommendation]
    verified = 3
    unverified = 1
    invalid = 0
    mean = (3 * 1.0 + 0.5) / 4
    result = AnalysisResult(
        analysis_id="a1",
        analysis_type="trend_explanation",
        schema_version="stage6-analyst-v1",
        target=AnalysisTarget(type="trend", id="1", key="k"),
        as_of=AS_OF,
        calculated_at=AS_OF + timedelta(minutes=1),
        created_at=AS_OF + timedelta(minutes=1),
        status="completed",
        summary="Summary",
        claims=claims,
        observed_facts=[generic],
        statistical_patterns=[pattern],
        hypotheses=[hypothesis],
        recommendations=[recommendation],
        confidence=AnalysisConfidence(
            evidence_confidence={"value": 0.8},
            pattern_support={"value": 0.72},
            grounding_validity=GroundingConfidence(
                value=mean,
                total_claims=4,
                verified_claims=verified,
                unverified_claims=unverified,
                invalid_claims=invalid,
            ),
        ),
        evidence=[
            EvidenceReference(
                evidence_id="ev_1", evidence_type="pattern_metric", source="s", value=0.5
            )
        ],
        evidence_fingerprint="f" * 64,
    )
    roundtripped = AnalysisResult.model_validate(
        json.loads(json.dumps(result.model_dump(mode="json"), ensure_ascii=False))
    )
    by_id = {claim.claim_id: claim for claim in roundtripped.claims}
    assert isinstance(by_id["f1"], Claim) and not isinstance(
        by_id["f1"], StatisticalPattern
    )
    assert isinstance(by_id["p1"], StatisticalPattern)
    assert by_id["p1"].pattern_id == "pattern_1"
    assert by_id["p1"].feature == "format"
    assert by_id["p1"].group_rate == 0.6
    assert by_id["p1"].lift == 2.0
    assert by_id["p1"].pattern_support == 0.72
    assert isinstance(by_id["h1"], Hypothesis)
    assert by_id["h1"].pattern_ids == ["p1"]
    assert by_id["h1"].hypothesis_confidence == 0.47
    assert by_id["h1"].alternative_explanations == ["Seasonality"]
    assert isinstance(by_id["r1"], Recommendation)
    assert by_id["r1"].rationale == "Supported by evidence"
    assert roundtripped.statistical_patterns[0].group_rate == 0.6


def test_analysis_result_projections_must_match_claim_content_strictly():
    base_claim = _valid_claim("c1")
    base_kwargs = dict(
        analysis_id="a1",
        analysis_type="trend_explanation",
        schema_version="v1",
        target=AnalysisTarget(type="trend", id="1", key="k"),
        as_of=AS_OF,
        calculated_at=AS_OF + timedelta(minutes=1),
        created_at=AS_OF + timedelta(minutes=1),
        status="completed",
        summary="Summary",
        evidence_fingerprint="f" * 64,
    )
    confidence = AnalysisConfidence(
        grounding_validity=GroundingConfidence(
            value=1.0,
            total_claims=1,
            verified_claims=1,
        )
    )
    # Matching projection passes.
    AnalysisResult(
        **base_kwargs,
        claims=[base_claim],
        observed_facts=[base_claim],
        confidence=confidence,
    )
    mutations = [
        {"statement": "Different"},
        {"evidence_ids": ["other"]},
        {"bindings": [{"evidence_id": "ev_1", "value": 0.5}]},
        {"confidence": 0.1},
        {"limitations": ["different"]},
        {"claim_type": "hypothesis"},
    ]
    for change in mutations:
        projected = Claim.model_validate({**base_claim.model_dump(), **change})
        with pytest.raises(ValidationError):
            AnalysisResult(
                **base_kwargs,
                claims=[base_claim],
                observed_facts=[projected],
                confidence=confidence,
            )
    # Specialized pattern content difference is also rejected.
    pattern = _valid_pattern("p1")
    pattern_grounding = AnalysisConfidence(
        grounding_validity=GroundingConfidence(
            value=1.0, total_claims=1, verified_claims=1
        )
    )
    changed_pattern = _valid_pattern("p1", group_rate=0.99)
    with pytest.raises(ValidationError):
        AnalysisResult(
            **base_kwargs,
            claims=[pattern],
            statistical_patterns=[changed_pattern],
            confidence=pattern_grounding,
        )


def test_summary_qualitative_high_requires_claims():
    with pytest.raises(ValidationError, match="summary_qualitative"):
        AnalysisResult(
            analysis_id="a1",
            analysis_type="trend_explanation",
            schema_version="v1",
            target=AnalysisTarget(type="trend", id="1", key="k"),
            as_of=AS_OF,
            calculated_at=AS_OF + timedelta(minutes=1),
            created_at=AS_OF + timedelta(minutes=1),
            status="insufficient_data",
            summary="No claims",
            confidence=AnalysisConfidence(summary_qualitative="high"),
            evidence_fingerprint="f" * 64,
        )


def test_money_contracts_enforce_numeric_18_6_bounds_and_no_float():
    def make_reservation(**kwargs):
        return BudgetReservation(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="q" * 64,
            reserved_at=AS_OF,
            expires_at=AS_OF + timedelta(minutes=2),
            **kwargs,
        )

    maximum = make_reservation(reserved_cost=Decimal("999999999999.999999"))
    assert maximum.reserved_cost == Decimal("999999999999.999999")
    assert make_reservation(reserved_cost=Decimal("0.1234560")).reserved_cost == Decimal(
        "0.123456"
    )
    for bad in (
        Decimal("1000000000000"),
        Decimal("1000000000000.000000"),
        Decimal("0.1234567"),
        Decimal("1e12"),
    ):
        with pytest.raises(ValidationError):
            make_reservation(reserved_cost=bad)
    for bad in (1.5, True, -Decimal("0.1"), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValidationError):
            make_reservation(reserved_cost=bad)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        BudgetUsage(budget_day="2026-01-01", cost_used=Decimal("1000000000000"))
    with pytest.raises(ValidationError):
        get_ai_config(daily_max_cost="999999999999.9999999")
    with pytest.raises(ValidationError):
        get_ai_config(price_input_per_million="1000000000000")


def test_budget_reservation_invariants_reject_contradictory_states():
    base = dict(
        budget_day="2026-01-01",
        provider="local",
        model="m",
        request_hash="q" * 64,
        reserved_at=AS_OF,
        expires_at=AS_OF + timedelta(minutes=2),
        reserved_input_tokens=100,
        reserved_output_tokens=200,
    )
    BudgetReservation(**base)

    def invalid(**changes):
        payload = {**base, **changes}
        with pytest.raises(ValidationError):
            BudgetReservation(**payload)

    # reserved cannot contain finished/late/actual data
    invalid(status="reserved", late_response_received=True, outcome_was_unknown=True)
    invalid(status="reserved", reconciled_at=AS_OF + timedelta(seconds=5))
    invalid(status="reserved", finished_at=AS_OF + timedelta(seconds=5))
    invalid(status="reserved", actual_requests=1)
    invalid(status="reserved", reservation_overrun=True, overrun_input_tokens=1)
    invalid(status="reserved", unknown_reason="x")
    invalid(status="reserved", duplicate_late_response_count=1)

    # expired_consumed requires flags and actual == reserved
    invalid(
        status="expired_consumed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        outcome_unknown=False,
        reconciliation_pending=True,
    )
    invalid(
        status="expired_consumed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        outcome_unknown=True,
        reconciliation_pending=True,
        reservation_overrun=True,
        overrun_input_tokens=0,
        overrun_output_tokens=0,
    )
    invalid(
        status="expired_consumed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        outcome_unknown=True,
        reconciliation_pending=True,
        late_response_received=True,
        outcome_was_unknown=True,
        reconciled_at=AS_OF + timedelta(seconds=1),
    )

    # terminal cannot remain pending/unknown
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        reconciliation_pending=True,
    )
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        outcome_unknown=True,
    )
    # late response requires outcome_was_unknown && reconciled_at
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        late_response_received=True,
        outcome_was_unknown=False,
        reconciled_at=AS_OF + timedelta(seconds=1),
    )
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        late_response_received=True,
        outcome_was_unknown=True,
    )
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=100,
        actual_output_tokens=200,
        outcome_was_unknown=True,
        reconciled_at=AS_OF + timedelta(seconds=1),
    )
    # actual >= reserved
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=99,
        actual_output_tokens=200,
    )
    # overrun consistency
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=150,
        actual_output_tokens=200,
        reservation_overrun=True,
        overrun_input_tokens=0,
    )
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=150,
        actual_output_tokens=200,
        reservation_overrun=False,
        overrun_input_tokens=50,
    )
    invalid(
        status="completed",
        actual_requests=1,
        actual_input_tokens=150,
        actual_output_tokens=200,
        reservation_overrun=False,
    )
    # valid overrun
    valid_overrun = BudgetReservation(
        **base,
        status="completed",
        actual_requests=1,
        actual_input_tokens=150,
        actual_output_tokens=200,
        reservation_overrun=True,
        overrun_input_tokens=50,
        overrun_output_tokens=0,
    )
    assert valid_overrun.overrun_input_tokens == 50


def test_repository_and_database_check_constraints_enforce_budget_and_money_bounds(
    repository,
):
    with pytest.raises(ValueError):
        repository.create_ai_run(
            run_key="k",
            calculated_at=AS_OF,
            as_of=AS_OF,
            analysis_type="trend_explanation",
            target_type="trend",
            target_id="1",
            target_key="k",
            algorithm_version="v1",
            schema_version="v1",
            evidence_fingerprint="f" * 64,
            estimated_cost=Decimal("1000000000000"),
        )
    with pytest.raises(ValueError):
        repository.create_ai_llm_call(
            budget_day="2026-01-01",
            provider="local",
            model="m",
            request_hash="h",
            reserved_at=AS_OF,
            expires_at=AS_OF + timedelta(minutes=1),
            status="expired_consumed",
            actual_requests=1,
            reserved_input_tokens=10,
            reserved_output_tokens=10,
            actual_input_tokens=5,
            actual_output_tokens=10,
            outcome_unknown=True,
            reconciliation_pending=True,
        )
    call_id = repository.create_ai_llm_call(
        budget_day="2026-01-01",
        provider="local",
        model="m",
        request_hash="h2",
        reserved_at=AS_OF,
        expires_at=AS_OF + timedelta(minutes=1),
        reserved_input_tokens=10,
        reserved_output_tokens=20,
    )
    with pytest.raises(ValueError):
        repository.update_ai_llm_call(
            call_id,
            status="completed",
            actual_requests=1,
            actual_input_tokens=5,
            actual_output_tokens=20,
        )
    # DB CHECK constraint rejects bypassing Pydantic validation via raw SQL.
    with pytest.raises(IntegrityError):
        with repository.db.session() as session:
            session.execute(
                text(
                    "UPDATE ai_llm_calls SET status='completed', actual_requests=1, "
                    "actual_input_tokens=5, actual_output_tokens=20 WHERE id=:id"
                ),
                {"id": call_id},
            )
    with pytest.raises(IntegrityError):
        with repository.db.session() as session:
            session.execute(
                text("UPDATE ai_llm_calls SET reservation_overrun=1, overrun_input_tokens=0 WHERE id=:id"),
                {"id": call_id},
            )
    with pytest.raises(IntegrityError):
        with repository.db.session() as session:
            session.execute(
                text(
                    "UPDATE ai_runs SET estimated_cost=1000000000000 WHERE run_key='missing'"
                )
            )
            session.execute(
                text(
                    "INSERT INTO ai_runs(run_key,attempt,calculated_at,as_of,analysis_type,"
                    "target_type,target_id,target_key,algorithm_version,schema_version,"
                    "evidence_fingerprint,created_at,estimated_cost) VALUES "
                    "('bad',1,'2026-01-01','2026-01-01','trend_explanation','trend','1','k',"
                    "'v1','v1','f', '2026-01-01', 1000000000000)"
                )
            )


def test_multi_source_contract_and_discovery_duplicates_cjk_and_formula():
    valid_sources = [
        {"pattern_id": "p1", "channel_ids_count": 2, "channel_set_hash": "h1"},
        {"pattern_id": "p2", "channel_ids_count": 2, "channel_set_hash": "h2"},
    ]
    result = MultiSourceResult(
        sources=valid_sources,
        pairwise=[{"a": "p1", "b": "p2", "jaccard": 0.1, "containment": 0.2, "merged": False}],
        clusters=[
            {"cluster_id": "c1", "pattern_ids": ["p1"], "channel_ids_count": 2},
            {"cluster_id": "c2", "pattern_ids": ["p2"], "channel_ids_count": 2},
        ],
        distinct_clusters=2,
        multi_source_synthesis=0.25,
    )
    assert result.multi_source_target_clusters == 5
    with pytest.raises(ValidationError):
        MultiSourceResult(
            sources=valid_sources,
            clusters=[
                {"cluster_id": "c1", "pattern_ids": ["p1", "p2"], "channel_ids_count": 2}
            ],
            distinct_clusters=1,
            multi_source_target_clusters=4,
            multi_source_synthesis=0.0,
        )
    with pytest.raises(ValidationError):
        MultiSourceResult(
            sources=valid_sources + [valid_sources[0]],
            clusters=[
                {"cluster_id": "c1", "pattern_ids": ["p1"], "channel_ids_count": 2},
                {"cluster_id": "c2", "pattern_ids": ["p2"], "channel_ids_count": 2},
            ],
            distinct_clusters=2,
            multi_source_synthesis=0.25,
        )
    with pytest.raises(ValidationError):
        MultiSourceResult(
            sources=valid_sources,
            clusters=[
                {"cluster_id": "c1", "pattern_ids": ["p1"], "channel_ids_count": 2},
                {"cluster_id": "c1", "pattern_ids": ["p2"], "channel_ids_count": 2},
            ],
            distinct_clusters=2,
            multi_source_synthesis=0.25,
        )
    with pytest.raises(ValidationError):
        MultiSourceResult(
            sources=valid_sources,
            clusters=[
                {"cluster_id": "c1", "pattern_ids": ["p1", "p2"], "channel_ids_count": 2},
                {"cluster_id": "c2", "pattern_ids": ["p2"], "channel_ids_count": 2},
            ],
            distinct_clusters=2,
            multi_source_synthesis=0.25,
        )
    with pytest.raises(ValidationError):
        MultiSourceResult(
            sources=valid_sources,
            clusters=[
                {"cluster_id": "c1", "pattern_ids": ["p1"], "channel_ids_count": 2},
                {"cluster_id": "c2", "pattern_ids": ["p2"], "channel_ids_count": 2},
            ],
            distinct_clusters=2,
            multi_source_synthesis=0.25,
            thresholds={"same_jaccard": 0.2, "same_containment": 0.6},
        )
    # Duplicates and CJK tokenization.
    assert tokenize_text("人工智能") == {"人工", "工智", "智能"}
    assert "hello" in tokenize_text("HeLLo, WORLD!")
    patterns = [
        {
            "pattern_id": "p1",
            "feature": "format",
            "description": "AI tools for classrooms",
            "supporting_channel_ids": ["c1", "c2"],
        },
        {
            "pattern_id": "p1",
            "feature": "format",
            "description": "duplicate source must be ignored",
            "supporting_channel_ids": ["c1", "c2"],
        },
        {
            "pattern_id": "p2",
            "feature": "format",
            "description": "AI tools for classrooms",
            "supporting_channel_ids": ["c2", "c3"],
        },
        {
            "pattern_id": "p3",
            "feature": "duration_bucket",
            "description": "cooking recipes for beginners",
            "supporting_channel_ids": ["c4"],
        },
    ]
    discovered = discover_multi_source(patterns)
    assert len(discovered.sources) == 3
    assert discovered.distinct_clusters == 2
    assert discovered.multi_source_synthesis == 0.25
    merged_pairs = [pair for pair in discovered.pairwise if pair.merged]
    assert any(pair.a == "p1" and pair.b == "p2" for pair in merged_pairs)
    explained = explain_multi_source(discovered)
    assert explained["distinct_clusters"] == 2
    assert len(explained["clusters"]) == 2
    assert explained["similarities"]
    assert any("not a probability" in item for item in explained["limitations"])


def test_config_ordering_and_arbitrary_dict_scoring_guards():
    with pytest.raises(ValidationError):
        get_ai_config(max_output_tokens=201, run_max_output_tokens=200)
    with pytest.raises(ValidationError):
        get_ai_config(run_max_output_tokens=201, daily_max_output_tokens=200)
    with pytest.raises(ValidationError):
        ConfidenceSummary(value=1.5)
    with pytest.raises(ValidationError):
        ConfidenceSummary(unexpected="dict bypass")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            evidence_quality=None,
            weights_used={"pattern_alignment": 0.5, "pattern_quality": 0.5},
            priority_score=80,
            priority_category="test_first",
        )
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            priority_score=80,
            priority_category="test_first",
            market_context={"probability_of_success": 0.9},
        )
    with pytest.raises(ValidationError):
        PriorityComponents(
            pattern_alignment=80,
            pattern_quality=80,
            originality_differentiation=80,
            priority_score=80,
            priority_category="test_first",
            market_context={"unexpected_key": 1},
        )


def test_backup_rejects_fake_schema_accepts_0009_and_handles_wal_checksums(tmp_path):
    # Valid schema 0009 backup must be accepted.
    path9 = tmp_path / "valid_0009.db"
    upgrade_database(sqlite_url(path9), "0009")
    verified9 = verify_stage6_backup(path9)
    assert verified9["schema_version"] == "0009"

    # Five table names with wrong columns must be rejected.
    fake = tmp_path / "fake.sqlite"
    connection = sqlite3.connect(fake)
    try:
        connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        connection.execute("INSERT INTO alembic_version VALUES ('0009')")
        for table_name in STAGE6_TABLES:
            connection.execute(f"CREATE TABLE {table_name} (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ValueError):
        verify_stage6_backup(fake)

    # Full schema DB with missing Stage 6 migration version is also rejected.
    bad_version = tmp_path / "bad_version.db"
    upgrade_database(sqlite_url(bad_version), "0009")
    connection = sqlite3.connect(bad_version)
    try:
        connection.execute("UPDATE alembic_version SET version_num='0008'")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ValueError, match="schema version"):
        verify_stage6_backup(bad_version)

    # WAL source backup captures committed WAL frames and does not delete source sidecars.
    wal_path = tmp_path / "wal.db"
    upgrade_database(sqlite_url(wal_path))
    clock = MutableClock(AS_OF)
    db = Database(sqlite_url(wal_path))
    try:
        repo = Repository(db, clock=clock)
        with db.session() as session:
            session.execute(
                text(
                    "INSERT INTO search_queries(phrase, \"order\", content_type, active, created_at, updated_at) "
                    "VALUES ('wal-only query','date','any',1,'2026-01-01T00:00:00','2026-01-01T00:00:00')"
                )
            )
        backup_path = tmp_path / "stage6_wal_backup.sqlite"
        backup = create_stage6_backup(db, backup_path, clock=clock)
        assert backup["schema_version"] == "0012"
        assert backup["table_counts"] == {name: 0 for name in STAGE6_TABLES}
        assert backup["created_at"] == AS_OF.isoformat()
        backup_conn = sqlite3.connect(backup_path)
        try:
            assert backup_conn.execute(
                "SELECT COUNT(*) FROM search_queries WHERE phrase='wal-only query'"
            ).fetchone()[0] == 1
        finally:
            backup_conn.close()
        # Generic migration backup is distinct from Stage 6 downgrade backup.
        generic_path = tmp_path / "generic_backup.sqlite"
        generic = create_database_backup(db, generic_path, clock=clock)
        assert generic["backup_kind"] == "database_migration"
        assert backup["backup_kind"] == "stage6_downgrade"
        assert generic["table_checksums"]["search_queries"]
        # Checksum mismatch is detected.
        with pytest.raises(ValueError, match="checksum"):
            verify_stage6_backup(
                backup_path,
                expected_checksums={**backup["table_checksums"], "ai_runs": "0" * 64},
            )
        with pytest.raises(ValueError, match="row counts"):
            verify_stage6_backup(
                backup_path,
                expected_counts={**backup["table_counts"], "ai_runs": 1},
            )
        with pytest.raises(FileExistsError):
            create_stage6_backup(db, backup_path, clock=clock)
        with pytest.raises(FileExistsError):
            create_database_backup(db, generic_path, clock=clock)
    finally:
        db.dispose()
