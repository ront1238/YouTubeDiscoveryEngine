from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from discovery.database import (
    AIAnalysis,
    AIAnalysisConcept,
    AIConcept,
    AILLMCall,
    AIRun,
    Database,
    Repository,
)

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def create_run(repository, *, run_key="run-key-1", attempt=1, **overrides) -> int:
    payload = {
        "run_key": run_key,
        "attempt": attempt,
        "calculated_at": AS_OF,
        "as_of": AS_OF,
        "analysis_type": "trend_explanation",
        "target_type": "trend",
        "target_id": "1",
        "target_key": "trend-key-1",
        "algorithm_version": "stage6-analyst-v1",
        "schema_version": "stage6-analyst-v1",
        "evidence_fingerprint": "f" * 64,
    }
    payload.update(overrides)
    return repository.create_ai_run(**payload)


def test_repository_creates_and_reads_ai_run_with_utc_and_decimal(repository, clock):
    clock.set(AS_OF + timedelta(minutes=5))
    run_id = create_run(
        repository,
        attempt=1,
        batch_id="batch-1",
        mode="deterministic",
        parameters={"language": "ru"},
        estimated_cost=Decimal("1.234567"),
        cost_currency="USD",
        cost_status="known",
        created_at="2026-01-01T15:05:00+03:00",
    )
    row = repository.get_ai_run(run_id)
    assert row is not None
    assert row["id"] == run_id
    assert row["run_key"] == "run-key-1"
    assert row["attempt"] == 1
    assert row["batch_id"] == "batch-1"
    assert row["mode"] == "deterministic"
    assert row["status"] == "running"
    assert row["analysis_language"] == "ru"
    assert row["as_of"] == AS_OF
    assert row["as_of"].utcoffset() == timedelta(0)
    assert row["calculated_at"].utcoffset() == timedelta(0)
    assert row["created_at"] == AS_OF + timedelta(minutes=5)
    assert row["created_at"].utcoffset() == timedelta(0)
    assert isinstance(row["estimated_cost"], Decimal)
    assert row["estimated_cost"] == Decimal("1.234567")
    assert row["parameters"] == {"language": "ru"}

    assert repository.get_ai_run(999999) is None
    with pytest.raises(ValueError):
        repository.get_ai_run()
    with pytest.raises(ValueError):
        repository.get_ai_run(1, run_key="x")


def test_run_key_attempt_uniqueness_cache_lookup_and_validation(repository):
    first = create_run(repository, run_key="same-key", attempt=1, target_key="t1")
    second = create_run(repository, run_key="same-key", attempt=2, target_key="t1")
    other = create_run(repository, run_key="other-key", attempt=1, target_key="t2")

    assert repository.get_ai_run(run_key="same-key")["id"] == second
    assert repository.get_ai_run(run_key="same-key", attempt=1)["id"] == first
    assert repository.get_ai_run(run_key="same-key", attempt=2)["id"] == second
    assert repository.get_ai_run(run_key="other-key")["id"] == other
    assert repository.get_ai_run(run_key="missing") is None

    with pytest.raises(IntegrityError):
        create_run(repository, run_key="same-key", attempt=1)
    with pytest.raises(IntegrityError):
        create_run(repository, run_key="other-key", attempt=1, target_key="different")

    with pytest.raises(ValueError):
        create_run(repository, run_key="")
    with pytest.raises(ValueError):
        create_run(repository, run_key="x" * 65)
    with pytest.raises(ValueError):
        create_run(repository, attempt=0)
    with pytest.raises(ValueError):
        create_run(repository, attempt=True)
    with pytest.raises(ValueError):
        create_run(repository, input_tokens=-1)
    with pytest.raises(ValueError):
        create_run(repository, estimated_cost=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        create_run(repository, estimated_cost=Decimal("-0.01"))


def test_analysis_and_concept_linking_and_decimal_ledger(repository, clock):
    clock.set(AS_OF)
    run_id = create_run(repository)
    analysis_id = repository.create_ai_analysis(
        ai_run_id=run_id,
        summary="summary",
        confidence={"grounding_validity": {"value": None, "total_claims": 0}},
        result={"claims": []},
        provenance={"as_of": AS_OF.isoformat()},
        limitations=["description_excluded_mvp"],
    )
    analysis = repository.get_ai_analysis(analysis_id)
    assert analysis is not None
    assert analysis["ai_run_id"] == run_id
    assert analysis["summary"] == "summary"
    assert analysis["created_at"] == AS_OF
    assert analysis["result"] == {"claims": []}

    with pytest.raises(IntegrityError):
        repository.create_ai_analysis(ai_run_id=run_id, summary="duplicate")
    with pytest.raises(LookupError):
        repository.create_ai_analysis(ai_run_id=999999)
    assert repository.get_ai_analysis(999999) is None

    concept_id = repository.create_ai_concept(
        concept_key="key-ru-1",
        concept_language="ru",
        name="Концепция",
        core_mechanic="механика",
        format_description="формат",
        target_audience={"segment": "студенты", "need": "понять тему"},
        priority_analysis_id=analysis_id,
        manual_review_status="needs_review",
        priority_score=77.96,
        priority_confidence=0.815,
        priority_category="test_first",
        priority_components={"audience_fit": None},
        priority_weights={"pattern_alignment": 0.25},
        similarity_warning={"flagged": False},
    )
    concept = repository.get_ai_concept(concept_id)
    assert concept is not None
    assert concept["concept_key"] == "key-ru-1"
    assert concept["concept_key_version"] == "concept-key-v1"
    assert concept["manual_review_status"] == "needs_review"
    assert concept["priority_analysis_id"] == analysis_id
    assert repository.get_ai_concept(concept_key="key-ru-1")["id"] == concept_id
    assert repository.get_ai_concept(concept_key="missing") is None
    with pytest.raises(ValueError):
        repository.get_ai_concept()
    with pytest.raises(ValueError):
        repository.get_ai_concept(1, concept_key="x")

    with pytest.raises(IntegrityError):
        repository.create_ai_concept(
            concept_key="key-ru-1", concept_language="en", name="duplicate"
        )
    with pytest.raises(ValueError):
        repository.create_ai_concept(
            concept_key="key-x",
            concept_language="ru",
            name="x",
            manual_review_status="published",
        )
    with pytest.raises(LookupError):
        repository.create_ai_concept(
            concept_key="key-y",
            concept_language="ru",
            name="y",
            priority_analysis_id=999999,
        )

    assert repository.link_analysis_concept(
        analysis_id=analysis_id,
        concept_id=concept_id,
        role="generated",
        analysis_snapshot={"priority_score": 77.96},
    ) is True
    # Idempotent: a duplicate link is rejected without creating a second row.
    assert repository.link_analysis_concept(
        analysis_id=analysis_id, concept_id=concept_id
    ) is False
    links = repository.list_analysis_concepts(analysis_id)
    assert len(links) == 1
    assert links[0]["concept_id"] == concept_id
    assert links[0]["analysis_id"] == analysis_id
    assert links[0]["role"] == "generated"
    assert links[0]["analysis_snapshot"] == {"priority_score": 77.96}
    with pytest.raises(ValueError):
        repository.link_analysis_concept(
            analysis_id=analysis_id, concept_id=concept_id, role="invalid"
        )
    with pytest.raises(LookupError):
        repository.link_analysis_concept(analysis_id=999, concept_id=concept_id)
    with pytest.raises(LookupError):
        repository.link_analysis_concept(analysis_id=analysis_id, concept_id=999)

    call_id = repository.create_ai_llm_call(
        ai_run_id=run_id,
        ai_analysis_id=analysis_id,
        budget_day="2026-01-01",
        provider="local",
        model="local-model",
        request_hash="q" * 64,
        reserved_at=AS_OF,
        expires_at=AS_OF + timedelta(minutes=2),
        reserved_requests=1,
        reserved_input_tokens=100,
        reserved_output_tokens=200,
        reserved_cost=Decimal("0.123456"),
        task="trend_explanation",
        metadata={"safe": True},
    )
    call = repository.get_ai_llm_call(call_id)
    assert call is not None
    assert call["status"] == "reserved"
    assert call["ai_run_id"] == run_id
    assert call["ai_analysis_id"] == analysis_id
    assert isinstance(call["reserved_cost"], Decimal)
    assert call["reserved_cost"] == Decimal("0.123456")
    assert call["reserved_at"] == AS_OF
    assert call["reserved_at"].utcoffset() == timedelta(0)
    assert call["metadata"] == {"safe": True}
    assert call["outcome_unknown"] is False
    assert call["reconciliation_pending"] is False
    assert call["reservation_overrun"] is False

    listed = repository.list_ai_llm_calls(ai_run_id=run_id, budget_day="2026-01-01", status="reserved")
    assert [item["id"] for item in listed] == [call_id]
    assert repository.list_ai_llm_calls(budget_day="2026-01-02") == []
    assert repository.list_ai_llm_calls(status="completed") == []
    assert repository.get_ai_llm_call(999999) is None
    with pytest.raises(ValueError):
        repository.list_ai_llm_calls(limit=0)

    with pytest.raises(ValueError):
        repository.create_ai_llm_call(
            budget_day="2026/01/01", provider="local", model="m",
            request_hash="h", reserved_at=AS_OF, expires_at=AS_OF,
        )
    with pytest.raises(ValueError):
        repository.create_ai_llm_call(
            budget_day="2026-01-01", provider="local", model="m",
            request_hash="h", reserved_at=AS_OF,
            expires_at=AS_OF - timedelta(seconds=1),
        )
    with pytest.raises(ValueError):
        repository.create_ai_llm_call(
            budget_day="2026-01-01", provider="local", model="m",
            request_hash="h", reserved_at=AS_OF, expires_at=AS_OF,
            status="unknown",
        )
    with pytest.raises(ValueError):
        repository.create_ai_llm_call(
            budget_day="2026-01-01", provider="local", model="m",
            request_hash="h", reserved_at=AS_OF, expires_at=AS_OF,
            reserved_requests=0,
        )
    with pytest.raises(ValueError):
        repository.create_ai_llm_call(
            budget_day="2026-01-01", provider="local", model="m",
            request_hash="h", reserved_at=AS_OF, expires_at=AS_OF,
            reserved_cost=1.5,  # type: ignore[arg-type]
        )
    with pytest.raises(LookupError):
        repository.create_ai_llm_call(
            budget_day="2026-01-01", provider="local", model="m",
            request_hash="h", reserved_at=AS_OF, expires_at=AS_OF,
            ai_run_id=999999,
        )
    with pytest.raises(LookupError):
        repository.create_ai_llm_call(
            budget_day="2026-01-01", provider="local", model="m",
            request_hash="h", reserved_at=AS_OF, expires_at=AS_OF,
            ai_analysis_id=999999,
        )


def test_deleting_run_removes_analyses_and_links_but_preserves_ledger_and_concepts(
    repository, clock
):
    clock.set(AS_OF)
    run_id = create_run(repository)
    analysis_id = repository.create_ai_analysis(ai_run_id=run_id, summary="s")
    concept_id = repository.create_ai_concept(
        concept_key="concept-key",
        concept_language="ru",
        name="Concept",
        format_description="format",
        core_mechanic="mechanic",
        priority_analysis_id=analysis_id,
    )
    repository.link_analysis_concept(analysis_id=analysis_id, concept_id=concept_id)
    call_id = repository.create_ai_llm_call(
        ai_run_id=run_id,
        ai_analysis_id=analysis_id,
        budget_day="2026-01-01",
        provider="openai_compatible",
        model="test-model",
        request_hash="q" * 64,
        reserved_at=AS_OF,
        expires_at=AS_OF + timedelta(minutes=2),
        reserved_input_tokens=10,
        reserved_output_tokens=20,
        reserved_cost=Decimal("0.010000"),
    )

    with repository.db.session() as session:
        run = session.get(AIRun, run_id)
        assert run is not None
        session.delete(run)

    with repository.db.session() as session:
        assert session.get(AIRun, run_id) is None
        assert session.get(AIAnalysis, analysis_id) is None
        assert session.query(AIAnalysisConcept).count() == 0
        assert session.get(AILLMCall, call_id) is not None
        ledger = session.get(AILLMCall, call_id)
        assert ledger is not None
        assert ledger.ai_run_id is None
        assert ledger.ai_analysis_id is None
        assert ledger.reserved_cost == Decimal("0.010000")
        assert ledger.budget_day == "2026-01-01"
        concept = session.get(AIConcept, concept_id)
        assert concept is not None
        assert concept.priority_analysis_id is None
        assert concept.concept_key == "concept-key"

    assert repository.get_ai_run(run_id) is None
    assert repository.get_ai_analysis(analysis_id) is None
    assert repository.get_ai_llm_call(call_id)["ai_run_id"] is None


def test_deleting_analysis_removes_links_and_keeps_concept(repository):
    run_id = create_run(repository)
    analysis_id = repository.create_ai_analysis(ai_run_id=run_id)
    concept_id = repository.create_ai_concept(
        concept_key="concept-key-2",
        concept_language="en",
        name="Concept",
        format_description="format",
        core_mechanic="mechanic",
        priority_analysis_id=analysis_id,
    )
    repository.link_analysis_concept(analysis_id=analysis_id, concept_id=concept_id)
    with repository.db.session() as session:
        analysis = session.get(AIAnalysis, analysis_id)
        assert analysis is not None
        session.delete(analysis)
    with repository.db.session() as session:
        assert session.query(AIAnalysisConcept).count() == 0
        concept = session.get(AIConcept, concept_id)
        assert concept is not None
        assert concept.priority_analysis_id is None
        assert session.get(AIAnalysis, analysis_id) is None
    assert repository.get_ai_concept(concept_id) is not None


def test_five_tables_and_numeric_columns_exist(database):
    inspector = inspect(database.engine)
    tables = set(inspector.get_table_names())
    assert {
        "ai_runs",
        "ai_analyses",
        "ai_concepts",
        "ai_analysis_concepts",
        "ai_llm_calls",
    } <= tables

    run_columns = {c["name"]: c for c in inspector.get_columns("ai_runs")}
    cost_type = run_columns["estimated_cost"]["type"]
    assert getattr(cost_type, "precision", None) == 18
    assert getattr(cost_type, "scale", None) == 6

    call_columns = {c["name"]: c for c in inspector.get_columns("ai_llm_calls")}
    required = {
        "budget_day",
        "expires_at",
        "status",
        "reserved_requests",
        "reserved_input_tokens",
        "reserved_output_tokens",
        "reserved_cost",
        "actual_requests",
        "actual_input_tokens",
        "actual_output_tokens",
        "actual_cost",
        "outcome_unknown",
        "outcome_was_unknown",
        "reconciliation_pending",
        "late_response_received",
        "reconciled_at",
        "unknown_reason",
        "terminal_reason",
        "reservation_overrun",
        "overrun_input_tokens",
        "overrun_output_tokens",
        "overrun_cost",
        "budget_limit_exceeded",
        "duplicate_late_response_count",
        "reported_usage",
    }
    assert required <= set(call_columns)
    for name in ("reserved_cost", "actual_cost", "overrun_cost"):
        column_type = call_columns[name]["type"]
        assert getattr(column_type, "precision", None) == 18
        assert getattr(column_type, "scale", None) == 6

    run_index_names = {index["name"] for index in inspector.get_indexes("ai_runs")}
    assert "ix_ai_runs_run_key" in run_index_names
    call_indexes = {index["name"] for index in inspector.get_indexes("ai_llm_calls")}
    assert "ix_ai_llm_calls_budget_day_status" in call_indexes
