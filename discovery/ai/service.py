from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from discovery.ai.budget import (
    BudgetError,
    BudgetGuard,
    BudgetLimitExceeded,
    execute_with_budget,
)
from discovery.ai.concepts import (
    CONCEPT_KEY_VERSION,
    ConceptGenerator,
)
from discovery.ai.config import AIConfig, AIConfigurationError
from discovery.ai.contracts import (
    AIRequest,
    AnalysisResult,
    Concept,
    EvidenceBundle,
    GeneratedConceptRef,
    MultiSourceResult,
)
from discovery.ai.evidence import EvidenceBuilder, merge_evidence
from discovery.ai.export import export_report
from discovery.ai.grounding import GroundingEngine
from discovery.ai.metadata_intelligence import (
    MetadataIntelligence,
    MetadataIntelligenceResult,
)
from discovery.ai.multi_source import MultiSourcePatternDiscovery
from discovery.ai.prioritizer import IdeaPrioritizer
from discovery.ai.providers import (
    AIProvider,
    AIProviderConfigurationError,
    AIProviderDisabledError,
    AIProviderError,
    DisabledProvider,
    build_provider,
)
from discovery.ai.trend_explainer import (
    ANALYST_ALGORITHM_VERSION,
    PROMPT_VERSION,
    SCHEMA_VERSION,
    TrendExplanationDraft,
    TrendExplainer,
    build_analysis_result,
)
from discovery.database.models import Opportunity, OpportunityRun
from discovery.database.repository import Repository
from discovery.redaction import redact_text
from discovery.timeutils import to_utc, utc_now

CONCEPT_SET_ANALYSIS_TYPE = "concept_set"


@dataclass(slots=True)
class AIAnalysisOutcome:
    result: AnalysisResult
    run_id: int
    analysis_row_id: int
    run_key: str
    attempt: int
    reused_existing: bool
    concepts: list[Concept] = field(default_factory=list)
    concept_row_ids: list[int] = field(default_factory=list)
    mode: str = "deterministic"
    llm_used: bool = False
    provider: str | None = None
    model: str | None = None
    token_usage: dict[str, Any] = field(default_factory=dict)
    ai_errors: list[str] = field(default_factory=list)
    evidence_bundle: EvidenceBundle | None = None
    metadata_result: MetadataIntelligenceResult | None = None
    multi_source_result: MultiSourceResult | None = None
    draft: TrendExplanationDraft | None = None


def _canonical_json(payload: object) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def compute_run_key(
    *,
    target_type: str,
    target_id: str,
    target_key: str,
    as_of: datetime,
    analysis_type: str,
    evidence_fingerprint: str,
    semantic_parameters: dict[str, Any],
    mode: str,
    provider: str | None,
    model: str | None,
    prompt_version: str | None,
    algorithm_version: str = ANALYST_ALGORITHM_VERSION,
    schema_version: str = SCHEMA_VERSION,
) -> str:
    """Semantic run key (attempt is intentionally excluded)."""

    envelope = {
        "target": {
            "type": target_type,
            "id": target_id,
            "key": target_key,
        },
        "as_of": to_utc(as_of).isoformat(),
        "analysis_type": analysis_type,
        "algorithm_version": algorithm_version,
        "schema_version": schema_version,
        "evidence_fingerprint": evidence_fingerprint,
        "semantic_parameters": semantic_parameters,
        "mode": mode,
        "provider": provider if mode == "hybrid" else None,
        "model": model if mode == "hybrid" else None,
        "prompt_version": prompt_version if mode == "hybrid" else None,
    }
    return hashlib.sha256(_canonical_json(envelope).encode("utf-8")).hexdigest()


def _multi_source_evidence_reference(multi_source: MultiSourceResult):
    from discovery.ai.contracts import EvidenceReference

    return EvidenceReference(
        evidence_id="multi_source_summary",
        evidence_type="metadata_summary",
        source="multi_source_pattern_discovery",
        value={
            "distinct_clusters": multi_source.distinct_clusters,
            "multi_source_synthesis": multi_source.multi_source_synthesis,
            "sources_count": len(multi_source.sources),
            "clusters_count": len(multi_source.clusters),
            "thresholds": multi_source.thresholds,
        },
        unit=None,
        video_ids=[],
        snapshot_ids=[],
        metadata={"reason": multi_source.reason},
    )


def _concept_from_row(row: dict[str, Any]) -> Concept:
    payload = {
        name: row.get(name)
        for name in Concept.model_fields
        if name in row
    }
    # Database-only fields are filtered out; JSON columns decode to dicts/lists.
    if payload.get("production_method") is None:
        payload["production_method"] = {"status": "unknown"}
    return Concept.model_validate(payload)


class AIAnalystService:
    """Complete Stage 6 AI Analyst pipeline, persistence and cache service."""

    def __init__(
        self,
        repository: Repository,
        *,
        config: AIConfig | None = None,
        clock=None,
        provider: AIProvider | None = None,
        budget_guard: BudgetGuard | None = None,
        tokenizer=None,
        batch_id: str | None = None,
    ) -> None:
        self.repository = repository
        self.db = repository.db
        self.config = config if config is not None else AIConfig()
        self._clock = clock if clock is not None else repository.now
        self.batch_id = batch_id
        self._explicit_provider = provider is not None
        self._provider_errors: list[str] = []
        if provider is not None:
            self.provider: AIProvider = provider
        else:
            try:
                self.provider = build_provider(self.config)
            except (AIProviderConfigurationError, AIConfigurationError) as exc:
                self.provider = DisabledProvider()
                self._provider_errors.append(
                    redact_text(str(exc), self.config.api_key.get_secret_value() if self.config.api_key else None)
                )
        self.ai_enabled = (
            not isinstance(self.provider, DisabledProvider)
            and self.provider.provider_name != "disabled"
            and (
                self._explicit_provider
                or self.config.effective_provider != "disabled"
            )
        )
        self.guard = (
            budget_guard
            if budget_guard is not None
            else BudgetGuard(
                repository,
                self.config,
                clock=self._clock,
                tokenizer=tokenizer,
            )
        )
        self.evidence_builder = EvidenceBuilder(repository, clock=self._clock)
        self.metadata_intelligence = MetadataIntelligence()
        self.multi_source = MultiSourcePatternDiscovery()
        self.trend_explainer = TrendExplainer()

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def _api_key_for_redaction(self) -> str | None:
        if self.config.api_key is None:
            return None
        return self.config.api_key.get_secret_value()

    def _semantic_parameters(
        self,
        *,
        include_concepts: bool,
        max_concepts: int,
        language: str,
        concept_language: str,
    ) -> dict[str, Any]:
        params = dict(self.config.semantic_parameters())
        params.update(
            {
                "include_concepts": bool(include_concepts),
                "max_concepts": int(max_concepts),
                "resolved_analysis_language": language,
                "resolved_concept_language": concept_language,
            }
        )
        return params

    def _resolve_languages(self, bundle: EvidenceBundle) -> tuple[str, str]:
        analysis_language = self.config.analysis_language
        if analysis_language == "trend":
            distributions = None
            for reference in bundle.evidence:
                if reference.evidence_id == "metadata_distributions" and isinstance(
                    reference.value, dict
                ):
                    distributions = reference.value.get("language_distribution")
                    break
            if isinstance(distributions, dict) and distributions:
                top = max(
                    distributions.items(),
                    key=lambda item: (item[1], str(item[0])),
                )[0]
                analysis_language = str(top).split("-")[0].lower() if top else "en"
            else:
                analysis_language = "en"
        if self.config.concept_language == "same_as_analysis":
            concept_language = analysis_language
        elif self.config.concept_language == "trend":
            concept_language = "trend"
        else:
            concept_language = self.config.concept_language
        return analysis_language, concept_language

    def _prepare_bundle(
        self,
        target_type: str,
        target_id: int,
        *,
        as_of: datetime | None,
    ) -> tuple[
        EvidenceBundle,
        MetadataIntelligenceResult,
        MultiSourceResult,
    ]:
        raw_bundle = self.evidence_builder.build(
            target_type, target_id, as_of=as_of
        )
        metadata = self.metadata_intelligence.analyze(raw_bundle)
        multi_source = self.multi_source.discover(metadata.patterns)
        extra = list(metadata.evidence)
        if multi_source is not None:
            extra.append(_multi_source_evidence_reference(multi_source))
        merged = merge_evidence(raw_bundle, extra) if extra else raw_bundle
        return merged, metadata, multi_source

    def _latest_run_for_key(self, run_key: str) -> dict[str, Any] | None:
        return self.repository.get_ai_run(run_key=run_key)

    def _cached_outcome(
        self,
        *,
        run: dict[str, Any],
        run_key: str,
        expected_mode: str,
    ) -> AIAnalysisOutcome | None:
        if run.get("status") not in {"completed", "partial", "insufficient_data"}:
            return None
        analysis = self.repository.get_ai_analysis_by_run(int(run["id"]))
        if analysis is None or not isinstance(analysis.get("result"), dict):
            return None
        try:
            result = AnalysisResult.model_validate(analysis["result"])
        except Exception:
            return None
        concept_rows = self.repository.list_analysis_concepts(int(analysis["id"]))
        concepts: list[Concept] = []
        concept_ids: list[int] = []
        for link in concept_rows:
            concept = self.repository.get_ai_concept(int(link["concept_id"]))
            if concept is None:
                continue
            try:
                concepts.append(_concept_from_row(concept))
                concept_ids.append(int(concept["id"]))
            except Exception:
                continue
        model_metadata = result.model_metadata or {}
        token_usage = (
            result.provenance.get("token_usage")
            if isinstance(result.provenance, dict)
            else None
        ) or model_metadata.get("token_usage") or {}
        return AIAnalysisOutcome(
            result=result,
            run_id=int(run["id"]),
            analysis_row_id=int(analysis["id"]),
            run_key=run_key,
            attempt=int(run["attempt"]),
            reused_existing=True,
            concepts=concepts,
            concept_row_ids=concept_ids,
            mode=str(model_metadata.get("mode") or run.get("mode") or "deterministic"),
            llm_used=bool(model_metadata.get("llm_used", False)),
            provider=model_metadata.get("provider") or run.get("provider"),
            model=model_metadata.get("model") or run.get("model"),
            token_usage=dict(token_usage) if isinstance(token_usage, dict) else {},
            ai_errors=list(model_metadata.get("ai_errors") or []),
        )

    def _ledger_usage_for_run(self, run_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        calls = self.repository.list_ai_llm_calls(ai_run_id=run_id, limit=1000)
        requests = 0
        input_tokens = 0
        output_tokens = 0
        cost = Decimal("0")
        missing_cost = 0
        for call in calls:
            if call.get("status") == "reserved":
                requests += int(call.get("reserved_requests") or 0)
                input_tokens += int(call.get("reserved_input_tokens") or 0)
                output_tokens += int(call.get("reserved_output_tokens") or 0)
                call_cost = call.get("reserved_cost")
            else:
                requests += int(call.get("actual_requests") or 0)
                input_tokens += int(call.get("actual_input_tokens") or 0)
                output_tokens += int(call.get("actual_output_tokens") or 0)
                call_cost = call.get("actual_cost")
            if call_cost is None:
                missing_cost += 1
            else:
                cost += Decimal(call_cost)
        prices = (
            self.config.price_input_per_million is not None
            and self.config.price_output_per_million is not None
            and self.config.cost_currency is not None
        )
        if prices:
            cost_status = "unknown_entries_present" if missing_cost else "known"
            cost_used: Decimal | None = cost
            cost_currency = self.config.cost_currency
        else:
            cost_status = "not_configured"
            cost_used = None
            cost_currency = None
        usage = {
            "requests": requests,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost": str(cost_used) if cost_used is not None else None,
            "cost_currency": cost_currency,
            "cost_status": cost_status,
            "calls_count": len(calls),
        }
        return usage, calls

    def _build_llm_explanation_payload(
        self,
        bundle: EvidenceBundle,
        metadata: MetadataIntelligenceResult,
        multi_source: MultiSourceResult,
        language: str,
    ) -> dict[str, Any]:
        patterns = [
            {
                "pattern_id": pattern.pattern_id,
                "feature": pattern.feature,
                "status": pattern.status,
                "n": pattern.n,
                "k": pattern.k,
                "supporting_channels": pattern.supporting_channels,
                "group_rate": pattern.group_rate,
                "baseline_rate": pattern.baseline_rate,
                "lift": pattern.lift,
                "pattern_support": pattern.pattern_support,
                "evidence_ids": pattern.evidence_ids,
            }
            for pattern in metadata.patterns
        ]
        evidence_ids = [
            {
                "evidence_id": ref.evidence_id,
                "evidence_type": ref.evidence_type,
                "unit": ref.unit,
            }
            for ref in bundle.evidence
        ]
        return {
            "language": language,
            "target": bundle.target.model_dump(mode="json"),
            "as_of": bundle.as_of.isoformat(),
            "trend": bundle.trend,
            "opportunity": bundle.opportunity,
            "metadata_summary": metadata.summary,
            "patterns": patterns,
            "multi_source": {
                "distinct_clusters": multi_source.distinct_clusters,
                "multi_source_synthesis": multi_source.multi_source_synthesis,
                "thresholds": multi_source.thresholds,
            },
            "evidence_ids": evidence_ids,
            "data_completeness": bundle.data_completeness,
            "data_freshness": bundle.data_freshness,
            "limitations": bundle.limitations + metadata.limitations,
        }

    @staticmethod
    def _explanation_system_prompt(language: str) -> str:
        language_text = "Russian" if language.lower().startswith("ru") else "English"
        return (
            "You are an evidence-grounded YouTube trend analyst. Respond in "
            f"{language_text} with only a single JSON object. Never invent metrics, "
            "facts, expected views, revenue, cost or probabilities. Use only the "
            "supplied deterministic analysis and evidence. Hypotheses must be phrased "
            "as unverified possibilities with alternative explanations. Invalid or "
            "ungrounded text will be rejected. Required JSON keys: summary (string, "
            "interpretation only, no new numbers unless present in evidence), "
            "hypotheses (array of {statement, evidence_ids, pattern_ids, "
            "alternative_explanations}), recommendations (array of {statement, "
            "evidence_ids, rationale}). Do not output observed_facts or "
            "statistical_patterns; those are fixed by deterministic analysis."
        )

    @staticmethod
    def _concept_system_prompt(language: str) -> str:
        language_text = "Russian" if language.lower().startswith("ru") else "English"
        return (
            "You are an original YouTube concept generator. Respond in "
            f"{language_text} with only one JSON object: "
            '{"concepts":[{"name","format_description","core_mechanic",'
            '"target_audience":{"segment","need","viewing_context"},'
            '"estimated_duration":{"min_seconds","max_seconds","basis"},'
            '"differentiation","differentiation_axes":[{"axis","description"}],'
            '"elements_from_observed_patterns":[{"element","pattern_id","role"}],'
            '"hypothesis_elements":[string],"risks":[string],'
            '"content_dependencies":[string]}]}. '
            "Use only pattern_ids provided in the input. Do not copy source video "
            "titles or subjects. Do not output expected views, revenue, income, RPM, "
            "production cost, probability of success or production_method. Audience "
            "is a hypothesis, not a measured fact. Produce original concepts that "
            "combine observed metadata patterns with a new example and framing."
        )

    def _call_provider(
        self,
        *,
        task: str,
        system_prompt: str,
        input_payload: dict[str, Any],
        response_schema: dict[str, Any],
        run_id: int,
    ) -> tuple[dict[str, Any] | None, str | None]:
        request = AIRequest(
            task=task,
            system_prompt=system_prompt,
            input_payload=input_payload,
            response_schema=response_schema,
            max_output_tokens=min(
                self.config.max_output_tokens,
                self.config.run_max_output_tokens,
            ),
            temperature=self.config.temperature,
        )
        try:
            response = execute_with_budget(
                self.guard,
                self.provider,
                request,
                ai_run_id=run_id,
                prompt_version=PROMPT_VERSION,
            )
        except AIProviderDisabledError:
            return None, None
        except BudgetLimitExceeded as exc:
            message = f"ai_budget_limit:{redact_text(str(exc), self._api_key_for_redaction())}"
            return None, message
        except AIProviderError as exc:
            message = (
                f"ai_provider_error:{type(exc).__name__}:"
                f"{redact_text(exc.sanitized_message, self._api_key_for_redaction())}"
            )
            return None, message
        except BudgetError as exc:
            message = f"ai_budget_error:{redact_text(str(exc), self._api_key_for_redaction())}"
            return None, message
        except Exception as exc:  # pragma: no cover - defensive fallback
            message = f"ai_error:{type(exc).__name__}:{redact_text(str(exc), self._api_key_for_redaction())}"
            return None, message
        if response.parsed is None:
            return None, "ai_invalid_response:parsed payload is NULL"
        return response.parsed, None

    def _analyze(
        self,
        target_type: str,
        target_id: int,
        *,
        as_of: datetime | None = None,
        analysis_type: str | None = None,
        regenerate: bool = False,
        include_concepts: bool = True,
        max_concepts: int = 3,
        batch_id: str | None = None,
    ) -> AIAnalysisOutcome:
        if target_type not in {"trend", "opportunity"}:
            raise ValueError("target_type must be trend or opportunity")
        if isinstance(target_id, bool) or not isinstance(target_id, int) or target_id < 1:
            raise ValueError("target_id must be a positive integer")
        if isinstance(max_concepts, bool) or not isinstance(max_concepts, int) or max_concepts < 1:
            raise ValueError("max_concepts must be a positive integer")
        resolved_analysis_type = analysis_type or (
            "trend_explanation" if target_type == "trend" else "opportunity_portfolio"
        )
        calculated_at = self._now()
        effective_as_of = to_utc(as_of) if as_of is not None else calculated_at
        if effective_as_of > calculated_at:
            raise ValueError("as_of must not be in the future relative to calculation time")

        bundle, metadata, multi_source = self._prepare_bundle(
            target_type, target_id, as_of=effective_as_of
        )
        analysis_language, concept_language = self._resolve_languages(bundle)
        bundle = merge_evidence(bundle, [])
        requested_mode = "hybrid" if self.ai_enabled else "deterministic"
        semantic_parameters = self._semantic_parameters(
            include_concepts=include_concepts,
            max_concepts=max_concepts,
            language=analysis_language,
            concept_language=concept_language,
        )
        provider_name = self.provider.provider_name if self.ai_enabled else None
        model_name = self.provider.model if self.ai_enabled else None
        prompt_version = PROMPT_VERSION if self.ai_enabled else None
        run_key = compute_run_key(
            target_type=target_type,
            target_id=bundle.target.id,
            target_key=bundle.target.key,
            as_of=effective_as_of,
            analysis_type=resolved_analysis_type,
            evidence_fingerprint=bundle.evidence_fingerprint,
            semantic_parameters=semantic_parameters,
            mode=requested_mode,
            provider=provider_name,
            model=model_name,
            prompt_version=prompt_version,
        )
        latest = self._latest_run_for_key(run_key)
        if latest is not None and not regenerate:
            cached = self._cached_outcome(
                run=latest, run_key=run_key, expected_mode=requested_mode
            )
            if cached is not None:
                cached.evidence_bundle = bundle
                cached.metadata_result = metadata
                cached.multi_source_result = multi_source
                return cached
        attempt = 1 if latest is None else int(latest["attempt"]) + 1

        run_id = self.repository.create_ai_run(
            run_key=run_key,
            attempt=attempt,
            batch_id=batch_id or self.batch_id,
            calculated_at=calculated_at,
            as_of=effective_as_of,
            analysis_type=resolved_analysis_type,
            target_type=target_type,
            target_id=bundle.target.id,
            target_key=bundle.target.key,
            algorithm_version=ANALYST_ALGORITHM_VERSION,
            schema_version=SCHEMA_VERSION,
            mode=requested_mode,
            provider=provider_name,
            model=model_name,
            prompt_version=prompt_version,
            analysis_language=analysis_language,
            concept_language=concept_language,
            status="running",
            parameters=semantic_parameters,
            requested_scope={
                "target_type": target_type,
                "target_id": target_id,
                "include_concepts": include_concepts,
                "max_concepts": max_concepts,
            },
            evidence_fingerprint=bundle.evidence_fingerprint,
        )
        ai_errors: list[str] = list(self._provider_errors)
        llm_used = False
        llm_payload: dict[str, Any] | None = None
        try:
            if self.ai_enabled:
                explanation_payload = self._build_llm_explanation_payload(
                    bundle, metadata, multi_source, analysis_language
                )
                parsed, error = self._call_provider(
                    task="trend_explanation",
                    system_prompt=self._explanation_system_prompt(analysis_language),
                    input_payload=explanation_payload,
                    response_schema={
                        "type": "object",
                        "required": ["summary", "hypotheses", "recommendations"],
                    },
                    run_id=run_id,
                )
                if error:
                    ai_errors.append(error)
                elif parsed is not None and any(
                    parsed.get(key)
                    for key in ("summary", "hypotheses", "recommendations")
                ):
                    llm_payload = parsed
                    llm_used = True

            draft = self.trend_explainer.explain(
                bundle,
                metadata,
                multi_source,
                language=analysis_language,
                llm_payload=llm_payload,
                llm_source_used=bool(llm_payload),
            )
            bundle = draft.bundle
            concepts: list[Concept] = []
            concept_generator = ConceptGenerator(
                originality_threshold=self.config.originality_similarity_threshold,
                originality_min_corpus=self.config.originality_min_corpus,
                max_concepts=max_concepts,
            )
            if include_concepts:
                llm_concepts_payload: object | None = None
                if self.ai_enabled:
                    concept_input = {
                        "language": concept_language,
                        "target": bundle.target.model_dump(mode="json"),
                        "trend": bundle.trend,
                        "patterns": [
                            {
                                "pattern_id": pattern.pattern_id,
                                "feature": pattern.feature,
                                "description": pattern.description,
                                "status": pattern.status,
                                "n": pattern.n,
                                "k": pattern.k,
                                "supporting_channels": pattern.supporting_channels,
                                "pattern_support": pattern.pattern_support,
                                "evidence_ids": pattern.evidence_ids,
                            }
                            for pattern in metadata.patterns
                            if pattern.status == "confirmed"
                        ],
                        "limitations": draft.limitations,
                        "evidence_ids": [
                            {
                                "evidence_id": ref.evidence_id,
                                "evidence_type": ref.evidence_type,
                            }
                            for ref in bundle.evidence
                        ],
                    }
                    parsed_concepts, error = self._call_provider(
                        task="concept_generation",
                        system_prompt=self._concept_system_prompt(concept_language),
                        input_payload=concept_input,
                        response_schema={
                            "type": "object",
                            "required": ["concepts"],
                        },
                        run_id=run_id,
                    )
                    if error:
                        ai_errors.append(error)
                    elif parsed_concepts is not None:
                        llm_concepts_payload = parsed_concepts
                        if isinstance(parsed_concepts, dict) and isinstance(
                            parsed_concepts.get("concepts"), list
                        ):
                            concepts = concept_generator.concepts_from_llm_payload(
                                parsed_concepts,
                                bundle=bundle,
                                metadata_result=metadata,
                                patterns=metadata.patterns,
                                language=concept_language,
                                max_concepts=max_concepts,
                                existing_concepts=self.repository.list_ai_concepts(limit=200),
                            )
                            if concepts:
                                llm_used = True
                            else:
                                ai_errors.append(
                                    "ai_invalid_concepts:no_valid_concepts_returned"
                                )
                if not concepts:
                    concepts = concept_generator.generate(
                        bundle,
                        metadata,
                        language=concept_language,
                        max_concepts=max_concepts,
                        existing_concepts=self.repository.list_ai_concepts(limit=200),
                    )
                # Recompute priority confidence/score against the final grounded
                # analysis confidence rather than generator placeholder 1.0.
                grounding_value = draft.grounding.value
                if concepts and grounding_value is not None:
                    prioritizer = IdeaPrioritizer(
                        evidence_confidence=bundle.evidence_confidence,
                        grounding_validity=grounding_value,
                        data_completeness=bundle.data_completeness,
                        pattern_support_by_id={
                            pattern.pattern_id: pattern.pattern_support
                            for pattern in metadata.patterns
                        },
                    )
                    market_context = concept_generator._market_context(bundle)
                    refreshed_concepts = []
                    for concept in concepts:
                        priority = prioritizer.prioritize(
                            concept,
                            metadata.patterns,
                            market_context=market_context,
                        )
                        payload = concept.model_dump()
                        payload["priority_components"] = priority.model_dump()
                        refreshed_concepts.append(Concept.model_validate(payload))
                    concepts = refreshed_concepts
            concept_refs = [
                GeneratedConceptRef(
                    concept_key=concept.concept_key,
                    concept_key_version=concept.concept_key_version,
                    concept_language=concept.concept_language,
                    priority_snapshot=(
                        concept.priority_components.model_dump(mode="json")
                        if concept.priority_components is not None
                        else {}
                    ),
                    similarity_warning_snapshot=(
                        concept.similarity_warning.model_dump(mode="json")
                        if concept.similarity_warning is not None
                        else {}
                    ),
                )
                for concept in concepts
            ]
            token_usage, calls = self._ledger_usage_for_run(run_id)
            actual_provider = (
                self.provider.provider_name if llm_used else None
            )
            actual_model = self.provider.model if llm_used else None
            actual_prompt_version = PROMPT_VERSION if llm_used else None
            actual_mode = "hybrid" if llm_used else "deterministic"
            daily_budget: dict[str, Any] | None = None
            try:
                budget_usage = self.guard.usage(now=calculated_at)
                daily_budget = budget_usage.model_dump(mode="json")
            except Exception:
                daily_budget = None
            model_metadata = {
                "mode": actual_mode,
                "llm_used": llm_used,
                "llm_requested": self.ai_enabled,
                "provider": actual_provider,
                "model": actual_model,
                "prompt_version": actual_prompt_version,
                "algorithm_version": ANALYST_ALGORITHM_VERSION,
                "schema_version": SCHEMA_VERSION,
                "token_usage": token_usage,
                "budget": {"daily_usage": daily_budget} if daily_budget else None,
                "ai_errors": ai_errors,
            }
            provenance = {
                "algorithm_version": ANALYST_ALGORITHM_VERSION,
                "schema_version": SCHEMA_VERSION,
                "prompt_version": actual_prompt_version,
                "provider": actual_provider,
                "model": actual_model,
                "mode": actual_mode,
                "as_of": effective_as_of.isoformat(),
                "calculated_at": calculated_at.isoformat(),
                "evidence_fingerprint": bundle.evidence_fingerprint,
                "target": bundle.target.model_dump(mode="json"),
                "run_key": run_key,
                "attempt": attempt,
                "source_snapshot_ids": {
                    "video_snapshot_ids": bundle.video_snapshot_ids,
                    "metadata_snapshot_ids": bundle.metadata_snapshot_ids,
                    "channel_snapshot_ids": bundle.channel_snapshot_ids,
                    "channel_metadata_snapshot_ids": bundle.channel_metadata_snapshot_ids,
                    "analytics_run_id": bundle.analytics_run_id,
                    "trend_id": bundle.trend_id,
                    "trend_run_id": bundle.trend_run_id,
                    "opportunity_id": bundle.opportunity_id,
                    "opportunity_run_id": bundle.opportunity_run_id,
                },
                "statistics_sources": bundle.statistics_sources,
                "token_usage": token_usage,
                "limitations_count": len(draft.limitations),
            }
            result = build_analysis_result(
                draft,
                analysis_id=f"analysis-{run_key[:16]}-a{attempt}",
                as_of=effective_as_of,
                calculated_at=calculated_at,
                created_at=calculated_at,
                analysis_type=resolved_analysis_type,
                generated_concepts=concept_refs,
                provenance=provenance,
                model_metadata=model_metadata,
                languages={
                    "analysis": analysis_language,
                    "concepts": concept_language,
                },
                status=None,
            )
            analysis_row_id = self.repository.create_ai_analysis(
                ai_run_id=run_id,
                summary=result.summary,
                confidence=result.confidence.model_dump(mode="json"),
                result=result.model_dump(mode="json"),
                provenance=provenance,
                limitations=result.limitations,
                created_at=calculated_at,
            )
            linked_ids: list[int] = []
            for concept in concepts:
                existing = self.repository.get_ai_concept(
                    concept_key=concept.concept_key
                )
                priority_payload = (
                    concept.priority_components.model_dump(mode="json")
                    if concept.priority_components is not None
                    else {}
                )
                warning_payload = (
                    concept.similarity_warning.model_dump(mode="json")
                    if concept.similarity_warning is not None
                    else None
                )
                history_entry = {
                    "analysis_id": analysis_row_id,
                    "run_id": run_id,
                    "as_of": effective_as_of.isoformat(),
                    "priority": priority_payload,
                }
                warning_entry = {
                    "analysis_id": analysis_row_id,
                    "run_id": run_id,
                    "as_of": effective_as_of.isoformat(),
                    "similarity_warning": warning_payload,
                }
                priority = concept.priority_components
                concept_fields = {
                    "target_audience": (
                        concept.target_audience.model_dump(mode="json")
                        if concept.target_audience is not None
                        else None
                    ),
                    "format_description": concept.format_description,
                    "core_mechanic": concept.core_mechanic,
                    "estimated_duration": (
                        concept.estimated_duration.model_dump(mode="json")
                        if concept.estimated_duration is not None
                        else None
                    ),
                    "production_method": concept.production_method.model_dump(mode="json"),
                    "differentiation": concept.differentiation,
                    "differentiation_axes": [
                        item.model_dump(mode="json")
                        for item in concept.differentiation_axes
                    ],
                    "elements_from_observed_patterns": [
                        item.model_dump(mode="json")
                        for item in concept.elements_from_observed_patterns
                    ],
                    "hypothesis_elements": list(concept.hypothesis_elements),
                    "supporting_evidence": list(concept.supporting_evidence),
                    "risks": list(concept.risks),
                    "content_dependencies": list(concept.content_dependencies),
                    "priority_analysis_id": analysis_row_id,
                    "priority_score": priority.priority_score if priority else None,
                    "priority_confidence": (
                        priority.priority_confidence if priority else None
                    ),
                    "priority_qualitative_confidence": (
                        priority.priority_qualitative_confidence if priority else None
                    ),
                    "priority_components": priority_payload,
                    "priority_weights": (
                        priority.weights_used
                        if priority and priority.weights_used
                        else (priority.weights_declared if priority else {})
                    ),
                    "priority_category": (
                        priority.priority_category if priority else None
                    ),
                    "similarity_warning": warning_payload,
                    "manual_review_status": concept.manual_review_status,
                    "manual_review_notes": concept.manual_review_notes,
                    "reviewed_at": concept.reviewed_at,
                }
                if existing is None:
                    concept_id = self.repository.create_ai_concept(
                        concept_key=concept.concept_key,
                        concept_key_version=concept.concept_key_version,
                        concept_language=concept.concept_language,
                        name=concept.name,
                        priority_history=[history_entry],
                        similarity_warning_history=[warning_entry],
                        created_at=calculated_at,
                        **concept_fields,
                    )
                    self.repository.link_analysis_concept(
                        analysis_id=analysis_row_id,
                        concept_id=concept_id,
                        role="generated",
                        analysis_snapshot={
                            "concept_key": concept.concept_key,
                            "priority_score": history_entry["priority"].get(
                                "priority_score"
                            ),
                            "priority_category": history_entry["priority"].get(
                                "priority_category"
                            ),
                        },
                    )
                else:
                    concept_id = int(existing["id"])
                    existing_priority_history = list(existing.get("priority_history") or [])
                    existing_warning_history = list(
                        existing.get("similarity_warning_history") or []
                    )
                    self.repository.update_ai_concept(
                        concept_id,
                        name=concept.name,
                        priority_history=[
                            *existing_priority_history,
                            history_entry,
                        ],
                        similarity_warning_history=[
                            *existing_warning_history,
                            warning_entry,
                        ],
                        **concept_fields,
                    )
                    self.repository.link_analysis_concept(
                        analysis_id=analysis_row_id,
                        concept_id=concept_id,
                        role="generated",
                        analysis_snapshot={
                            "concept_key": concept.concept_key,
                            "priority_score": history_entry["priority"].get(
                                "priority_score"
                            ),
                            "priority_category": history_entry["priority"].get(
                                "priority_category"
                            ),
                        },
                    )
                linked_ids.append(concept_id)
            for call in calls:
                if call.get("ai_analysis_id") is None:
                    try:
                        self.repository.update_ai_llm_call(
                            int(call["id"]), ai_analysis_id=analysis_row_id
                        )
                    except Exception:
                        pass
            estimated_cost = (
                Decimal(str(token_usage["cost"]))
                if token_usage.get("cost") is not None
                else None
            )
            cost_status = token_usage.get("cost_status")
            cost_currency = token_usage.get("cost_currency")
            run_status = (
                "completed"
                if result.status == "completed"
                else "partial"
                if result.status in {"partial", "insufficient_data"}
                else "failed"
            )
            self.repository.update_ai_run(
                run_id,
                status=run_status,
                mode=actual_mode,
                provider=actual_provider,
                model=actual_model,
                prompt_version=actual_prompt_version,
                analyses_count=1,
                ai_calls_count=int(token_usage.get("calls_count", 0)),
                input_tokens=int(token_usage.get("input_tokens", 0)),
                output_tokens=int(token_usage.get("output_tokens", 0)),
                estimated_cost=estimated_cost,
                cost_currency=cost_currency,
                cost_status=cost_status,
                limitations={"notes": result.limitations},
            )
            return AIAnalysisOutcome(
                result=result,
                run_id=run_id,
                analysis_row_id=analysis_row_id,
                run_key=run_key,
                attempt=attempt,
                reused_existing=False,
                concepts=concepts,
                concept_row_ids=linked_ids,
                mode=actual_mode,
                llm_used=llm_used,
                provider=actual_provider,
                model=actual_model,
                token_usage=token_usage,
                ai_errors=ai_errors,
                evidence_bundle=bundle,
                metadata_result=metadata,
                multi_source_result=multi_source,
                draft=draft,
            )
        except Exception as exc:
            message = redact_text(
                f"{type(exc).__name__}: {exc}", self._api_key_for_redaction()
            )
            try:
                self.repository.update_ai_run(
                    run_id,
                    status="failed",
                    limitations={"error": message},
                )
            except Exception:
                pass
            raise

    # ----------------------------------------------------------- public API

    def analyze_trend(
        self,
        trend_id: int,
        *,
        as_of: datetime | None = None,
        regenerate: bool = False,
        include_concepts: bool = True,
        max_concepts: int = 3,
    ) -> AIAnalysisOutcome:
        return self._analyze(
            "trend",
            trend_id,
            as_of=as_of,
            analysis_type="trend_explanation",
            regenerate=regenerate,
            include_concepts=include_concepts,
            max_concepts=max_concepts,
        )

    def analyze_opportunity(
        self,
        opportunity_id: int,
        *,
        as_of: datetime | None = None,
        regenerate: bool = False,
        include_concepts: bool = True,
        max_concepts: int = 3,
    ) -> AIAnalysisOutcome:
        return self._analyze(
            "opportunity",
            opportunity_id,
            as_of=as_of,
            analysis_type="opportunity_portfolio",
            regenerate=regenerate,
            include_concepts=include_concepts,
            max_concepts=max_concepts,
        )

    def top_opportunity_ids(
        self, *, limit: int = 5, as_of: datetime | None = None
    ) -> list[int]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        effective_as_of = to_utc(as_of) if as_of is not None else self._now()
        with self.db.session() as session:
            run = session.scalar(
                select(OpportunityRun)
                .where(OpportunityRun.as_of <= effective_as_of)
                .order_by(OpportunityRun.as_of.desc(), OpportunityRun.id.desc())
                .limit(1)
            )
            if run is None:
                return []
            opportunities = list(
                session.scalars(
                    select(Opportunity).where(
                        Opportunity.opportunity_run_id == run.id
                    )
                ).all()
            )
            opportunities.sort(
                key=lambda item: (
                    item.opportunity_score is not None,
                    item.opportunity_score if item.opportunity_score is not None else 0.0,
                    item.potential_score if item.potential_score is not None else 0.0,
                    item.evidence_confidence,
                    -item.id,
                ),
                reverse=True,
            )
            return [int(item.id) for item in opportunities[:limit]]

    def analyze_top_opportunities(
        self,
        *,
        limit: int = 5,
        as_of: datetime | None = None,
        regenerate: bool = False,
        include_concepts: bool = True,
        max_concepts: int = 3,
    ) -> list[AIAnalysisOutcome]:
        opportunity_ids = self.top_opportunity_ids(limit=limit, as_of=as_of)
        if not opportunity_ids:
            return []
        batch_id = self.batch_id or str(uuid.uuid4())
        outcomes: list[AIAnalysisOutcome] = []
        for opportunity_id in opportunity_ids:
            outcomes.append(
                self._analyze(
                    "opportunity",
                    opportunity_id,
                    as_of=as_of,
                    analysis_type="opportunity_portfolio",
                    regenerate=regenerate,
                    include_concepts=include_concepts,
                    max_concepts=max_concepts,
                    batch_id=batch_id,
                )
            )
        return outcomes

    def generate_concepts(
        self,
        target_type: str,
        target_id: int,
        *,
        as_of: datetime | None = None,
        regenerate: bool = False,
        max_concepts: int = 3,
    ) -> AIAnalysisOutcome:
        return self._analyze(
            target_type,
            target_id,
            as_of=as_of,
            analysis_type=(
                "trend_explanation" if target_type == "trend" else "opportunity_portfolio"
            ),
            regenerate=regenerate,
            include_concepts=True,
            max_concepts=max_concepts,
        )

    def regenerate_concepts_for_analysis(
        self,
        analysis_row_id: int,
        *,
        max_concepts: int = 3,
    ) -> AIAnalysisOutcome:
        analysis = self.repository.get_ai_analysis(analysis_row_id)
        if analysis is None:
            raise LookupError(f"AI analysis {analysis_row_id} does not exist")
        run = self.repository.get_ai_run(int(analysis["ai_run_id"]))
        if run is None:
            raise LookupError(f"AI run {analysis['ai_run_id']} does not exist")
        target_type = str(run["target_type"])
        target_id = int(str(run["target_id"]))
        return self._analyze(
            target_type,
            target_id,
            as_of=run["as_of"],
            analysis_type=str(run["analysis_type"]),
            regenerate=True,
            include_concepts=True,
            max_concepts=max_concepts,
        )

    regenerate_concepts = regenerate_concepts_for_analysis

    def get_analysis_outcome(
        self, analysis_row_id: int
    ) -> AIAnalysisOutcome | None:
        analysis = self.repository.get_ai_analysis(analysis_row_id)
        if analysis is None:
            return None
        run = self.repository.get_ai_run(int(analysis["ai_run_id"]))
        if run is None:
            return None
        result = AnalysisResult.model_validate(analysis["result"])
        concept_rows = self.repository.list_analysis_concepts(analysis_row_id)
        concepts: list[Concept] = []
        concept_ids: list[int] = []
        for link in concept_rows:
            concept = self.repository.get_ai_concept(int(link["concept_id"]))
            if concept is None:
                continue
            try:
                concepts.append(_concept_from_row(concept))
                concept_ids.append(int(concept["id"]))
            except Exception:
                continue
        model_metadata = result.model_metadata or {}
        token_usage = (
            result.provenance.get("token_usage")
            if isinstance(result.provenance, dict)
            else None
        ) or model_metadata.get("token_usage") or {}
        return AIAnalysisOutcome(
            result=result,
            run_id=int(run["id"]),
            analysis_row_id=analysis_row_id,
            run_key=str(run["run_key"]),
            attempt=int(run["attempt"]),
            reused_existing=True,
            concepts=concepts,
            concept_row_ids=concept_ids,
            mode=str(model_metadata.get("mode") or run.get("mode") or "deterministic"),
            llm_used=bool(model_metadata.get("llm_used", False)),
            provider=model_metadata.get("provider") or run.get("provider"),
            model=model_metadata.get("model") or run.get("model"),
            token_usage=dict(token_usage) if isinstance(token_usage, dict) else {},
            ai_errors=list(model_metadata.get("ai_errors") or []),
        )

    def export_analysis(
        self,
        *,
        analysis_row_id: int | None = None,
        run_id: int | None = None,
        fmt: str = "json",
        output_path: str | None = None,
        now: datetime | None = None,
    ) -> str:
        if analysis_row_id is None and run_id is None:
            raise ValueError("analysis_row_id or run_id is required")
        if analysis_row_id is not None and run_id is not None:
            raise ValueError("provide only one of analysis_row_id or run_id")
        analysis = None
        if analysis_row_id is not None:
            analysis = self.repository.get_ai_analysis(analysis_row_id)
        else:
            analysis = self.repository.get_ai_analysis_by_run(int(run_id))  # type: ignore[arg-type]
        if analysis is None:
            raise LookupError("AI analysis not found")
        result = AnalysisResult.model_validate(analysis["result"])
        concepts: list[Concept] = []
        for link in self.repository.list_analysis_concepts(int(analysis["id"])):
            row = self.repository.get_ai_concept(int(link["concept_id"]))
            if row is None:
                continue
            try:
                concepts.append(_concept_from_row(row))
            except Exception:
                continue
        token_usage = (
            result.provenance.get("token_usage")
            if isinstance(result.provenance, dict)
            else None
        ) or result.model_metadata.get("token_usage")
        if output_path is not None:
            return export_report(
                result,
                fmt=fmt,
                output_path=output_path,
                concepts=concepts,
                token_usage=token_usage if isinstance(token_usage, dict) else None,
            )
        return export_report(
            result,
            fmt=fmt,
            concepts=concepts,
            token_usage=token_usage if isinstance(token_usage, dict) else None,
        )

    def provider_readiness(self) -> dict[str, Any]:
        from discovery.ai.providers import provider_readiness

        readiness = provider_readiness(self.config)
        if self._explicit_provider:
            readiness = self.provider.readiness()
            readiness["mode"] = "hybrid" if self.ai_enabled else "deterministic"
            readiness["enabled"] = self.ai_enabled
        if self._provider_errors:
            readiness["issues"] = list(readiness.get("issues") or []) + self._provider_errors
            readiness["ready"] = False
        return readiness

    def budget_usage(self, *, now: datetime | None = None):
        return self.guard.usage(now=now)

    def history(self, *, limit: int = 50) -> list[dict[str, object]]:
        return self.repository.list_ai_runs(limit=limit)

    def list_concepts(self, *, limit: int = 100) -> list[dict[str, object]]:
        return self.repository.list_ai_concepts(limit=limit)


def analyze_trend(
    repository: Repository,
    trend_id: int,
    **kwargs: Any,
) -> AIAnalysisOutcome:
    return AIAnalystService(repository).analyze_trend(trend_id, **kwargs)


def analyze_opportunity(
    repository: Repository,
    opportunity_id: int,
    **kwargs: Any,
) -> AIAnalysisOutcome:
    return AIAnalystService(repository).analyze_opportunity(opportunity_id, **kwargs)
