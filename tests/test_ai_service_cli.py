from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from discovery.ai import (
    AIAnalystService,
    AIConfig,
    FakeProvider,
)
from discovery.ai.providers import ProviderMalformedResponseError
from discovery.database import Database, Repository
from discovery.database.migrations import upgrade_database
from discovery.opportunities import OpportunityEngine
from discovery.trends import TrendEngine
from main import main
from tests.ai_helpers import AS_OF, seed_pipeline_dataset
from tests.conftest import MutableClock, sqlite_url


def _analysis_response():
    return {
        "parsed": {
            "summary": "Observed metadata patterns are consistent with packaging conventions.",
            "hypotheses": [
                {
                    "statement": "Viewers may prefer clear practical framing, but this is unverified.",
                    "evidence_ids": ["trend_summary"],
                    "pattern_ids": [],
                    "alternative_explanations": ["Distribution effects"],
                }
            ],
            "recommendations": [
                {
                    "statement": "Run a small original pilot and compare against a control.",
                    "evidence_ids": ["trend_summary"],
                    "rationale": "Bounded test.",
                }
            ],
        },
        "input_tokens": 200,
        "output_tokens": 50,
    }


def _concept_response(pattern_id=None):
    link = (
        [{"element": "format", "pattern_id": pattern_id, "role": "primary"}]
        if pattern_id
        else []
    )
    return {
        "parsed": {
            "concepts": [
                {
                    "name": "Classroom Technology Decision Guide",
                    "format_description": "A long-form practical guide using a new example.",
                    "core_mechanic": "Compare two classroom workflows and let viewers choose.",
                    "target_audience": {
                        "segment": "Teachers evaluating tools",
                        "need": "Practical clarity",
                    },
                    "estimated_duration": {
                        "min_seconds": 600,
                        "max_seconds": 1800,
                        "basis": "hypothesis",
                    },
                    "differentiation": "New example and decision framework.",
                    "differentiation_axes": [
                        {"axis": "perspective", "description": "Decision framework"}
                    ],
                    "elements_from_observed_patterns": link,
                    "hypothesis_elements": ["Audience need is hypothetical."],
                    "risks": ["Adoption may differ by region."],
                    "content_dependencies": ["transcript", "visual"],
                }
            ]
        },
        "input_tokens": 300,
        "output_tokens": 100,
    }


def test_service_deterministic_pipeline_persistence_cache_and_semantic_run_key(
    database, clock
):
    repository = Repository(database, clock=clock)
    trend_result, opportunity_result = seed_pipeline_dataset(repository, clock)
    trend_id = int(trend_result.rows[0]["id"])
    opportunity_id = int(opportunity_result.rows[0]["opportunity_id"])
    service = AIAnalystService(
        repository,
        config=AIConfig(enabled=False, analysis_language="en", concept_language="en"),
        clock=clock,
    )
    outcome = service.analyze_trend(trend_id, as_of=AS_OF)
    assert outcome.reused_existing is False
    assert outcome.attempt == 1
    assert outcome.mode == "deterministic"
    assert outcome.llm_used is False
    assert outcome.provider is None and outcome.model is None
    result = outcome.result
    assert result.status == "completed"
    assert result.target.type == "trend"
    assert result.observed_facts
    assert result.statistical_patterns
    assert all(
        p.grounding_status != "invalid_grounding" for p in result.statistical_patterns
    )
    assert all(h.grounding_status == "unverified_claim" for h in result.hypotheses)
    assert result.recommendations
    assert outcome.concepts
    assert result.generated_concepts
    assert all(
        concept.priority_components is not None
        and concept.priority_components.audience_fit is None
        and concept.production_method.status == "unknown"
        for concept in outcome.concepts
    )
    assert repository.list_ai_llm_calls() == []
    assert len(repository.list_ai_runs()) == 1
    assert len(repository.list_ai_analyses()) == 1
    run_row = repository.get_ai_run(outcome.run_id)
    assert run_row is not None
    assert run_row["mode"] == "deterministic"
    assert run_row["provider"] is None
    assert run_row["status"] == "completed"
    assert run_row["evidence_fingerprint"] == result.evidence_fingerprint
    analysis_row = repository.get_ai_analysis(outcome.analysis_row_id)
    assert analysis_row is not None
    assert analysis_row["result"]["analysis_id"] == result.analysis_id
    provenance = analysis_row["provenance"]
    assert provenance["source_snapshot_ids"]["video_snapshot_ids"]
    assert provenance["source_snapshot_ids"]["metadata_snapshot_ids"]
    assert provenance["algorithm_version"] == "stage6-analyst-v1"
    assert provenance["evidence_fingerprint"] == result.evidence_fingerprint
    assert provenance["token_usage"]["requests"] == 0
    linked = repository.list_analysis_concepts(outcome.analysis_row_id)
    assert len(linked) == len(outcome.concept_row_ids)
    stored_concept = repository.get_ai_concept(outcome.concept_row_ids[0])
    assert stored_concept is not None
    assert stored_concept["priority_history"]

    # Cache hit: same semantic params returns stored result without new run/LLM.
    cached = service.analyze_trend(trend_id, as_of=AS_OF)
    assert cached.reused_existing is True
    assert cached.run_id == outcome.run_id
    assert cached.attempt == 1
    assert cached.analysis_row_id == outcome.analysis_row_id
    assert [concept.concept_key for concept in cached.concepts] == [
        concept.concept_key for concept in outcome.concepts
    ]
    assert len(repository.list_ai_runs()) == 1
    assert len(repository.list_ai_analyses()) == 1

    # Explicit regeneration increments attempt with the same run_key.
    regenerated = service.analyze_trend(trend_id, as_of=AS_OF, regenerate=True)
    assert regenerated.reused_existing is False
    assert regenerated.run_id != outcome.run_id
    assert regenerated.run_key == outcome.run_key
    assert regenerated.attempt == 2
    assert len(repository.list_ai_runs()) == 2
    assert len(repository.list_ai_analyses()) == 2
    old_analysis = repository.get_ai_analysis(outcome.analysis_row_id)
    assert old_analysis is not None
    assert old_analysis["result"]["analysis_id"] == outcome.result.analysis_id
    # Regeneration of identical concept keys preserves history and never conflicts.
    for concept in regenerated.concepts:
        existing = repository.get_ai_concept(concept_key=concept.concept_key)
        assert existing is not None
        assert len(existing["priority_history"]) >= 2
    regenerated_explicit = service.regenerate_concepts_for_analysis(
        outcome.analysis_row_id
    )
    assert regenerated_explicit.attempt == 3
    assert regenerated_explicit.run_key == outcome.run_key

    # Different semantic params (language/max concepts) create a new run key.
    different_params = service.analyze_trend(
        trend_id, as_of=AS_OF, max_concepts=1
    )
    assert different_params.run_key != outcome.run_key
    assert different_params.attempt == 1
    assert different_params.reused_existing is False
    # Different as_of changes evidence fingerprint and run key.
    clock.advance(hours=1)
    different_as_of = service.analyze_trend(
        trend_id, as_of=AS_OF + timedelta(hours=1)
    )
    assert different_as_of.run_key != outcome.run_key
    assert different_as_of.result.as_of == AS_OF + timedelta(hours=1)

    # Opportunity analysis and top portfolio.
    clock.set(AS_OF)
    opportunity_outcome = service.analyze_opportunity(opportunity_id, as_of=AS_OF)
    assert opportunity_outcome.result.target.type == "opportunity"
    assert opportunity_outcome.result.target.id == str(opportunity_id)
    assert (
        opportunity_outcome.result.confidence.evidence_confidence.value
        == pytest.approx(opportunity_result.rows[0]["evidence_confidence"] / 100.0)
    )
    top = service.analyze_top_opportunities(limit=5, as_of=AS_OF)
    assert len(top) == 1
    assert top[0].result.target.type == "opportunity"
    assert top[0].reused_existing is True  # already cached from analyze_opportunity
    assert service.top_opportunity_ids(limit=5, as_of=AS_OF) == [opportunity_id]

    # Export JSON and Markdown with concepts/priorities/warnings and metadata.
    json_report = service.export_analysis(
        analysis_row_id=outcome.analysis_row_id, fmt="json"
    )
    payload = json.loads(json_report)
    for key in (
        "summary",
        "observed_facts",
        "statistical_patterns",
        "hypotheses",
        "recommendations",
        "evidence",
        "confidence",
        "limitations",
        "concepts",
        "token_usage",
        "evidence_fingerprint",
        "provenance",
    ):
        assert key in payload
    assert payload["concepts"]
    assert payload["concepts"][0]["priority_components"]["audience_fit"] is None
    markdown_report = service.export_analysis(
        analysis_row_id=outcome.analysis_row_id, fmt="markdown"
    )
    for heading in (
        "## Summary",
        "## Observed Facts",
        "## Statistical Patterns",
        "## Hypotheses",
        "## Recommendations",
        "## Generated Concepts and Priorities",
        "## Evidence",
        "## Limitations",
        "## Data Sources",
    ):
        assert heading in markdown_report
    assert "deterministic (no LLM was used)" in markdown_report
    assert "audience_fit=NULL" in markdown_report
    out_path = Path(os.environ.get("TEMP", ".")) / "ai_export_test.md"
    service.export_analysis(
        run_id=outcome.run_id, fmt="markdown", output_path=str(out_path)
    )
    assert out_path.exists()
    out_path.unlink(missing_ok=True)


def test_service_llm_hybrid_grounding_persistence_and_fallback(
    database, clock
):
    repository = Repository(database, clock=clock)
    trend_result, _ = seed_pipeline_dataset(repository, clock)
    trend_id = int(trend_result.rows[0]["id"])
    config = AIConfig(
        enabled=True,
        provider="local",
        base_url="http://127.0.0.1:11434/v1",
        model="local-model",
        analysis_language="en",
        concept_language="en",
    )
    # Find a confirmed pattern id from deterministic pre-analysis to build a valid LLM concept link.
    from discovery.ai import EvidenceBuilder, MetadataIntelligence, merge_evidence

    bundle = EvidenceBuilder(repository, clock=clock).build_trend(trend_id, as_of=AS_OF)
    metadata = MetadataIntelligence().analyze(bundle)
    confirmed = [p for p in metadata.patterns if p.status == "confirmed"]
    pattern_id = confirmed[0].pattern_id if confirmed else None
    provider = FakeProvider([_analysis_response(), _concept_response(pattern_id)])
    service = AIAnalystService(repository, config=config, clock=clock, provider=provider)
    outcome = service.analyze_trend(trend_id, as_of=AS_OF)
    assert outcome.mode == "hybrid"
    assert outcome.llm_used is True
    assert outcome.provider == "fake"
    assert outcome.model == "fake-model"
    assert outcome.result.model_metadata["llm_used"] is True
    assert outcome.result.model_metadata["provider"] == "fake"
    assert outcome.result.model_metadata["model"] == "fake-model"
    assert outcome.result.provenance["prompt_version"]
    assert any(h.claim_id.startswith("llm_hypothesis_") for h in outcome.result.hypotheses)
    assert any(
        r.claim_id.startswith("llm_recommendation_")
        for r in outcome.result.recommendations
    )
    assert outcome.token_usage["requests"] == 2
    calls = repository.list_ai_llm_calls(ai_run_id=outcome.run_id)
    assert len(calls) == 2
    assert all(call["status"] == "completed" for call in calls)
    assert all(call["ai_analysis_id"] == outcome.analysis_row_id for call in calls)
    assert len(provider.calls) == 2
    assert outcome.concepts
    assert outcome.concepts[0].name == "Classroom Technology Decision Guide"
    assert outcome.concepts[0].production_method.status == "unknown"
    assert outcome.concepts[0].priority_components is not None
    assert outcome.concepts[0].priority_components.audience_fit is None
    assert "expected_views" not in outcome.result.model_dump()
    run_row = repository.get_ai_run(outcome.run_id)
    assert run_row["mode"] == "hybrid"
    assert run_row["provider"] == "fake"
    assert run_row["ai_calls_count"] == 2
    assert run_row["input_tokens"] == outcome.token_usage["input_tokens"]
    assert outcome.result.provenance["token_usage"]["requests"] == 2
    assert outcome.result.model_metadata["budget"]["daily_usage"]["requests_used"] == 2

    # Cache hit must not call LLM again or consume budget.
    cached = service.analyze_trend(trend_id, as_of=AS_OF)
    assert cached.reused_existing is True
    assert len(provider.calls) == 2
    assert len(repository.list_ai_llm_calls()) == 2

    # Malformed responses fall back deterministically, with ledger invalid_response.
    fallback_provider = FakeProvider(["not json", "not json"])
    fallback_service = AIAnalystService(
        repository, config=config, clock=clock, provider=fallback_provider
    )
    fallback = fallback_service.analyze_trend(
        trend_id, as_of=AS_OF, regenerate=True
    )
    assert fallback.mode == "deterministic"
    assert fallback.llm_used is False
    assert fallback.ai_errors
    assert fallback.result.observed_facts
    assert fallback.result.statistical_patterns
    assert fallback.concepts
    assert any(
        "ai_provider_error" in error for error in fallback.ai_errors
    )
    fallback_calls = repository.list_ai_llm_calls(ai_run_id=fallback.run_id)
    assert len(fallback_calls) == 2
    assert all(call["status"] == "invalid_response" for call in fallback_calls)

    # Budget limit on second call falls back for concepts while keeping first LLM result.
    limited_config = AIConfig(
        enabled=True,
        provider="local",
        base_url="http://127.0.0.1:11434/v1",
        model="local-model",
        analysis_language="en",
        concept_language="en",
        daily_max_requests=1,
        run_max_requests=1,
    )
    limited_provider = FakeProvider([_analysis_response()])
    clock.set(AS_OF + timedelta(days=2))
    limited_service = AIAnalystService(
        repository, config=limited_config, clock=clock, provider=limited_provider
    )
    limited = limited_service.analyze_trend(
        trend_id, as_of=AS_OF, regenerate=True
    )
    clock.set(AS_OF)
    assert limited.llm_used is True
    assert any("ai_budget_limit" in error for error in limited.ai_errors)
    assert limited.concepts  # deterministic fallback concepts
    assert len(repository.list_ai_llm_calls(ai_run_id=limited.run_id)) == 1


def _clear_ai_env(monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith("AI_"):
            monkeypatch.delenv(key, raising=False)


def _cli_db(monkeypatch, tmp_path):
    _clear_ai_env(monkeypatch)
    path = tmp_path / "ai_cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "15")
    monkeypatch.setenv("AI_ANALYSIS_LANGUAGE", "en")
    monkeypatch.setenv("AI_CONCEPT_LANGUAGE", "en")
    url = sqlite_url(path)
    upgrade_database(url)
    clock = MutableClock(AS_OF)
    with Database(url) as db:
        repo = Repository(db, clock=clock)
        seed_pipeline_dataset(repo, clock)
    return path


def test_cli_ai_commands_work_offline_and_export(monkeypatch, tmp_path, capsys):
    path = _cli_db(monkeypatch, tmp_path)
    as_of_arg = AS_OF.isoformat()

    assert main(["ai", "config"]) == 0
    out = capsys.readouterr().out
    assert "AI CONFIGURATION" in out
    assert "deterministic by default" in out
    assert "api_key_configured: False" in out
    assert "valid=True" in out

    assert main(["ai", "provider"]) == 0
    out = capsys.readouterr().out
    assert "AI PROVIDER READINESS" in out
    assert "AI is disabled" in out
    assert "No request was sent" in out

    # Missing/invalid target ids.
    assert main(["ai", "trend"]) == 2
    assert "trend id is required" in capsys.readouterr().err
    assert main(["ai", "trend", "999", "--as-of", as_of_arg]) == 1
    assert "not found" in capsys.readouterr().err
    assert main(["ai", "export"]) == 2
    assert "provide exactly one" in capsys.readouterr().err

    # Analyze trend, then verify cache hit is reported honestly.
    assert main(["ai", "trend", "1", "--as-of", as_of_arg]) == 0
    out = capsys.readouterr().out
    assert "Mode: deterministic (AI disabled; no LLM was used)" in out
    assert "OBSERVED FACTS" in out
    assert "STATISTICAL PATTERNS" in out
    assert "HYPOTHESES" in out
    assert "RECOMMENDATIONS" in out
    assert "CONCEPTS" in out
    assert "LIMITATIONS" in out
    assert "audience_fit=NULL" in out
    assert main(["ai", "analyze-trend", "--trend-id", "1", "--as-of", as_of_arg]) == 0
    cached_out = capsys.readouterr().out
    assert "reused saved analysis" in cached_out
    assert "Mode: deterministic (AI disabled; no LLM was used)" in cached_out

    assert main(["ai", "opportunity", "1", "--as-of", as_of_arg]) == 0
    assert "opportunity #1" in capsys.readouterr().out
    assert main(["ai", "top", "--limit", "1", "--as-of", as_of_arg]) == 0
    top_out = capsys.readouterr().out
    assert "AI ANALYST RUN" in top_out
    assert "opportunity #1" in top_out

    # Concept regeneration increments attempt and preserves history.
    assert main(["ai", "regenerate-concepts", "--trend-id", "1", "--as-of", as_of_arg]) == 0
    regen_out = capsys.readouterr().out
    assert "attempt=2" in regen_out
    assert main(["ai", "concepts", "--analysis-id", "1"]) == 0
    concepts_out = capsys.readouterr().out
    assert "CONCEPTS" in concepts_out
    assert main(["ai", "concepts", "--analysis-id", "1", "--regenerate"]) == 0
    assert "attempt=3" in capsys.readouterr().out

    assert main(["ai", "history"]) == 0
    history_out = capsys.readouterr().out
    assert "AI ANALYSIS HISTORY" in history_out
    assert "attempt=3" in history_out
    assert main(["ai", "history", "--json"]) == 0
    history_json = json.loads(capsys.readouterr().out)
    assert isinstance(history_json, list) and history_json

    assert main(["ai", "list-concepts"]) == 0
    list_out = capsys.readouterr().out
    assert "SAVED AI CONCEPTS" in list_out
    assert "priority=" in list_out
    assert main(["ai", "list-concepts", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)

    assert main(["ai", "budget"]) == 0
    budget_out = capsys.readouterr().out
    assert "AI BUDGET USAGE" in budget_out
    assert "not configured" in budget_out
    assert "defaults:" in budget_out
    assert main(["ai", "budget", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["requests_used"] == 0
    assert main(["ai", "usage"]) == 0
    assert "No AI LLM calls recorded." in capsys.readouterr().out

    json_path = tmp_path / "report.json"
    md_path = tmp_path / "report.md"
    assert main([
        "ai", "export", "--analysis-id", "1", "--format", "json",
        "--output", str(json_path),
    ]) == 0
    assert "Exported AI analysis" in capsys.readouterr().out
    exported = json.loads(json_path.read_text(encoding="utf-8"))
    assert exported["analysis_id"]
    assert exported["concepts"]
    assert exported["statistical_patterns"]
    assert main([
        "ai", "export", "--run-id", "1", "--format", "markdown",
        "--output", str(md_path),
    ]) == 0
    assert "# Stage 6 AI Analyst Report" in md_path.read_text(encoding="utf-8")
    assert main(["ai", "export", "--analysis-id", "1", "--format", "json"]) == 0
    assert '"analysis_id"' in capsys.readouterr().out

    # Invalid AI environment is reported as configuration error, secrets never printed.
    monkeypatch.setenv("AI_MAX_OUTPUT_TOKENS", "30000")
    monkeypatch.setenv("AI_RUN_MAX_OUTPUT_TOKENS", "20000")
    assert main(["ai", "config"]) == 2
    captured = capsys.readouterr()
    assert "AI configuration error" in captured.err

    # Secret never appears in config output even when configured.
    monkeypatch.delenv("AI_MAX_OUTPUT_TOKENS", raising=False)
    monkeypatch.delenv("AI_RUN_MAX_OUTPUT_TOKENS", raising=False)
    secret = "sk-super-secret-cli-value"
    monkeypatch.setenv("AI_API_KEY", secret)
    monkeypatch.setenv("AI_PROVIDER", "openai_compatible")
    monkeypatch.setenv("AI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("AI_MODEL", "m")
    # enabled remains false (AI disabled by default), config command shows configured key bool only.
    assert main(["ai", "config"]) == 0
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert "api_key_configured: True" in captured.out

    # Backup CLI command writes a verified backup without downgrading DB.
    backup_path = tmp_path / "cli_backup.sqlite"
    assert main(["ai", "backup", "--output", str(backup_path)]) == 0
    backup_out = json.loads(capsys.readouterr().out)
    assert backup_out["backup_kind"] == "database_migration"
    assert backup_out["integrity_check"] == "ok"
    assert backup_path.exists()
