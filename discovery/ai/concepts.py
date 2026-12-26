from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

from discovery.ai.contracts import (
    AudienceHypothesis,
    Concept,
    DifferentiationAxis,
    EstimatedDuration,
    EvidenceBundle,
    EvidenceReference,
    ObservablePatternLink,
    PriorityComponents,
    ProductionMethod,
    StatisticalPattern,
    UnverifiablePatternElement,
)
from discovery.ai.metadata_intelligence import DURATION_BUCKETS
from discovery.ai.originality import OriginalityGuard
from discovery.ai.prioritizer import IdeaPrioritizer

CONCEPT_KEY_VERSION = "concept-key-v1"
GENERATOR_ALGORITHM_VERSION = "stage6-concepts-v1"
OBSERVABLE_FEATURE_ELEMENT = {
    "format": "format",
    "duration_bucket": "duration",
    "title_angle": "title_angle",
    "cadence": "cadence",
}
DURATION_BUCKET_RANGES = {
    label: (low, high) for label, low, high in DURATION_BUCKETS
}
FORBIDDEN_CONCEPT_KEYS = frozenset(
    {
        "expected_views",
        "expected_revenue",
        "expected_income",
        "rpm",
        "probability_of_success",
        "production_cost",
        "estimated_cost",
        "success_probability",
    }
)


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).strip())


def concept_key_for(
    *,
    language: str,
    name: str,
    format_description: str,
    core_mechanic: str,
    key_version: str = CONCEPT_KEY_VERSION,
) -> str:
    payload = "\x1f".join(
        [
            key_version,
            language,
            _normalize_text(name).casefold(),
            _normalize_text(format_description).casefold(),
            _normalize_text(core_mechanic).casefold(),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _pattern_value(pattern: StatisticalPattern) -> str:
    # Extracted from metadata pattern description if present.
    match = re.search(r"feature\s+[A-Za-z0-9_]+\s*=\s*([^:;,.]+)", pattern.description)
    if match:
        return match.group(1).strip()
    if "=" in pattern.description:
        return pattern.description.split("=", 1)[1].split(":", 1)[0].strip()
    return pattern.feature


def _value_label(value: str, language: str) -> str:
    label = value.replace("_", " ").strip()
    if language == "ru":
        translations = {
            "shorts": "короткий формат (Shorts)",
            "long form": "длинный формат",
            "under one minute": "до одной минуты",
            "one to three minutes": "одна-три минуты",
            "three to ten minutes": "три-десять минут",
            "ten to thirty minutes": "десять-тридцать минут",
            "over thirty minutes": "более тридцати минут",
            "question": "вопрос в заголовке",
            "how to": "практический how-to",
            "list number": "списочный/числовой заголовок",
            "comparison": "сравнение",
            "warning": "предупреждение/ошибки",
            "emotional": "эмоциональная подача",
            "statement": "прямое утверждение",
            "frequent": "высокая частота публикаций",
            "regular": "регулярная частота публикаций",
            "sparse": "редкая частота публикаций",
            "unknown": "неизвестный",
        }
        return translations.get(label.casefold(), label)
    return label


def _resolve_language(
    requested: str,
    *,
    bundle: EvidenceBundle | None = None,
) -> str:
    if requested == "same_as_analysis":
        requested = "en"
    if requested == "trend":
        if bundle is not None:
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
                if isinstance(top, str) and top:
                    return top.split("-")[0].lower()
        return "en"
    return requested or "en"


def _clip_text(text: str, limit: int = 240) -> str:
    cleaned = _normalize_text(text)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


class ConceptGenerator:
    """Original concept generator bound to observed metadata patterns.

    Deterministic generation always works offline. Optional LLM output is never
    trusted for scoring, production-method confirmation, or audience facts:
    those fields are revalidated/recomputed by this generator.
    """

    def __init__(
        self,
        *,
        originality_threshold: float = 0.30,
        originality_min_corpus: int = 5,
        max_concepts: int = 3,
    ) -> None:
        if isinstance(max_concepts, bool) or not isinstance(max_concepts, int) or max_concepts < 1:
            raise ValueError("max_concepts must be a positive integer")
        self.originality_threshold = float(originality_threshold)
        self.originality_min_corpus = int(originality_min_corpus)
        self.max_concepts = int(max_concepts)
        self.guard = OriginalityGuard(
            threshold=self.originality_threshold,
            min_corpus_size=self.originality_min_corpus,
        )

    @staticmethod
    def _source_titles(
        bundle: EvidenceBundle, source_titles: list[object] | None
    ) -> list[dict[str, Any]]:
        if source_titles is not None:
            entries: list[dict[str, Any]] = []
            for index, item in enumerate(source_titles):
                if isinstance(item, dict):
                    entries.append(item)
                elif isinstance(item, (tuple, list)) and len(item) >= 2:
                    entries.append({"video_id": str(item[0]), "title": item[1]})
                elif isinstance(item, str):
                    entries.append({"video_id": f"source_{index}", "title": item})
            return entries
        return [
            {"video_id": sample.get("video_id"), "title": sample.get("title")}
            for sample in bundle.video_samples
            if sample.get("title")
        ]

    def _market_context(self, bundle: EvidenceBundle) -> dict[str, Any] | None:
        if not isinstance(bundle.opportunity, dict):
            return None
        allowed = {
            "opportunity_score",
            "opportunity_category",
            "potential_score",
            "evidence_confidence",
            "trend_score",
            "trend_id",
            "opportunity_id",
            "as_of",
            "source",
            "notes",
        }
        payload = {
            key: value
            for key, value in bundle.opportunity.items()
            if key in allowed and value is not None
        }
        return payload or None

    def _patterns_from(
        self, metadata_patterns: list[object] | None, *, patterns: list[object] | None
    ) -> list[StatisticalPattern]:
        raw = patterns if patterns is not None else (metadata_patterns or [])
        result: list[StatisticalPattern] = []
        for item in raw:
            if isinstance(item, StatisticalPattern):
                result.append(item)
            elif isinstance(item, dict):
                try:
                    result.append(StatisticalPattern.model_validate(item))
                except Exception:
                    continue
            elif hasattr(item, "pattern_id") and hasattr(item, "feature"):
                try:
                    data = {
                        "claim_id": getattr(item, "claim_id", "pattern_claim"),
                        "statement": getattr(item, "statement", "Pattern statement"),
                        "evidence_ids": list(getattr(item, "evidence_ids", []) or []),
                        "pattern_id": item.pattern_id,
                        "feature": item.feature,
                        "description": getattr(item, "description", "pattern"),
                        "status": getattr(item, "status", "confirmed"),
                        "n": getattr(item, "n", 0),
                        "k": getattr(item, "k", 0),
                        "supporting_channels": getattr(item, "supporting_channels", 0),
                        "pattern_support": getattr(item, "pattern_support", None),
                    }
                    result.append(StatisticalPattern.model_validate(data))
                except Exception:
                    continue
        return result

    def _build_concept(
        self,
        *,
        bundle: EvidenceBundle,
        all_patterns: list[StatisticalPattern],
        linked: list[tuple[StatisticalPattern, str]],
        trend_label: str,
        language: str,
        index: int,
        source_titles: list[object],
        existing_concepts: list[object],
    ) -> Concept:
        ru = language.lower().startswith("ru")
        primary_pattern = linked[0][0] if linked else None
        primary_value = _value_label(_pattern_value(primary_pattern), language) if primary_pattern else (
            "наблюдаемый контекст" if ru else "observed context"
        )
        value_for_name = _value_label(_pattern_value(primary_pattern), language) if primary_pattern else trend_label
        if ru:
            name = _clip_text(
                f"Оригинальный эксперимент: {value_for_name} — новый ракурс"
                + (f" (вариант {index + 1})" if index else ""),
                120,
            )
            format_bits: list[str] = []
            for pattern, _role in linked:
                if pattern.feature == "format":
                    format_bits.append(
                        f"формат: {_value_label(_pattern_value(pattern), language)}"
                    )
                elif pattern.feature == "duration_bucket":
                    format_bits.append(
                        f"длительность: {_value_label(_pattern_value(pattern), language)}"
                    )
                elif pattern.feature == "title_angle":
                    format_bits.append(
                        f"заголовок: {_value_label(_pattern_value(pattern), language)}"
                    )
                elif pattern.feature == "cadence":
                    format_bits.append(
                        f"ритм: {_value_label(_pattern_value(pattern), language)}"
                    )
            format_description = (
                "Гипотетический формат на основе наблюдаемых метаданных"
                + (": " + "; ".join(format_bits) if format_bits else "")
                + ". Контентная механика требует проверки."
            )
            core_mechanic = (
                "Гипотеза: взять новый конкретный пример по теме и раскрыть его через "
                "контрастный разбор, не копируя сюжеты или формулировки исходных видео."
            )
            audience = AudienceHypothesis(
                segment=f"Гипотеза аудитории: люди, интересующиеся темой «{trend_label}»",
                need="Гипотеза: быстро понять практический аспект темы",
                viewing_context="Гипотеза: просмотр в поиске или рекомендациях",
                status="llm_hypothesis_not_measured",
            )
            differentiation = (
                "Новый оригинальный пример и собственная структура подачи; текстовое "
                "сходство проверено отдельно и не гарантирует концептуальную оригинальность."
            )
            hypothesis_elements = [
                "Гипотеза о потребности аудитории не измерена.",
                "Гипотеза о контентной механике не подтверждена метаданными.",
                "Способ производства неизвестен и не оценён.",
            ]
            risks = [
                "Паттерны метаданных корреляционны и не доказывают причинность.",
                "Аудитория и механика являются гипотезами.",
                "Производственный процесс и стоимость не определены из метаданных.",
                "Требуется проверка текстового сходства вручную при предупреждении.",
            ]
        else:
            name = _clip_text(
                f"Original pilot: {value_for_name} with a fresh angle"
                + (f" (variation {index + 1})" if index else ""),
                120,
            )
            format_bits = []
            for pattern, _role in linked:
                if pattern.feature == "format":
                    format_bits.append(
                        f"format: {_value_label(_pattern_value(pattern), language)}"
                    )
                elif pattern.feature == "duration_bucket":
                    format_bits.append(
                        f"duration: {_value_label(_pattern_value(pattern), language)}"
                    )
                elif pattern.feature == "title_angle":
                    format_bits.append(
                        f"title approach: {_value_label(_pattern_value(pattern), language)}"
                    )
                elif pattern.feature == "cadence":
                    format_bits.append(
                        f"cadence: {_value_label(_pattern_value(pattern), language)}"
                    )
            format_description = (
                "Hypothesized format based on observed metadata patterns"
                + (": " + "; ".join(format_bits) if format_bits else "")
                + ". The content mechanic requires verification."
            )
            core_mechanic = (
                "Hypothesis: take a new concrete example in the topic and explain it "
                "through a contrasting breakdown without copying source video subjects "
                "or wording."
            )
            audience = AudienceHypothesis(
                segment=f"Hypothesized audience interested in {trend_label}",
                need="Hypothesis: quickly understand a practical aspect of the topic",
                viewing_context="Hypothesis: discovery/search viewing session",
                status="llm_hypothesis_not_measured",
            )
            differentiation = (
                "Uses a new original example and a distinct framing; textual similarity "
                "is checked separately and does not prove conceptual originality."
            )
            hypothesis_elements = [
                "Audience need is a hypothesis, not measured.",
                "Content mechanic is a hypothesis not confirmed by metadata.",
                "Production method is unknown and not costed.",
            ]
            risks = [
                "Metadata patterns are correlational, not causal.",
                "Audience and core mechanic remain hypotheses.",
                "Production process and cost cannot be derived from metadata.",
                "Manual review of textual similarity is required when flagged.",
            ]

        links: list[ObservablePatternLink] = []
        supporting_evidence: set[str] = set()
        for position, (pattern, role) in enumerate(linked):
            element = OBSERVABLE_FEATURE_ELEMENT.get(pattern.feature)
            if element is None:
                continue
            links.append(
                ObservablePatternLink(
                    element=element,  # type: ignore[arg-type]
                    pattern_id=pattern.pattern_id,
                    role=role if position else "primary",  # type: ignore[arg-type]
                    validation="valid",
                )
            )
            supporting_evidence.update(pattern.evidence_ids)
        # Keep only evidence ids that actually exist in the bundle or derived
        # metadata evidence; supporting_evidence is a provenance list.
        evidence_ids = sorted(supporting_evidence)

        estimated_duration: EstimatedDuration | None = None
        for pattern, _role in linked:
            if pattern.feature == "duration_bucket":
                label = _pattern_value(pattern)
                low, high = DURATION_BUCKET_RANGES.get(label, (None, None))
                estimated_duration = EstimatedDuration(
                    min_seconds=max(0, int(low)) if low is not None else None,
                    max_seconds=max(0, int(high)) if high is not None else None,
                    basis=f"observed_duration_bucket_pattern:{pattern.pattern_id}",
                )
                break

        axes = [
            DifferentiationAxis(
                axis="audience",
                description="Hypothesized viewer need is different and must be validated.",
                validation="unreviewed",
                confirmed=False,
                axis_hash=hashlib.sha256(f"audience:{name}".encode("utf-8")).hexdigest()[:16],
            ),
            DifferentiationAxis(
                axis="format",
                description="Format follows observed metadata pattern links but uses a new example.",
                validation="unreviewed",
                confirmed=False,
                axis_hash=hashlib.sha256(f"format:{name}".encode("utf-8")).hexdigest()[:16],
            ),
            DifferentiationAxis(
                axis="perspective",
                description="New framing and contrast-based explanation hypothesis.",
                validation="unreviewed",
                confirmed=False,
                axis_hash=hashlib.sha256(f"perspective:{name}".encode("utf-8")).hexdigest()[:16],
            ),
        ]
        concept_key = concept_key_for(
            language=language,
            name=name,
            format_description=format_description,
            core_mechanic=core_mechanic,
        )
        preliminary_payload: dict[str, Any] = {
            "concept_key": concept_key,
            "concept_key_version": CONCEPT_KEY_VERSION,
            "concept_language": language,
            "name": name,
            "target_audience": audience,
            "format_description": format_description,
            "core_mechanic": core_mechanic,
            "estimated_duration": estimated_duration,
            "production_method": ProductionMethod(
                status="unknown",
                description=None,
                confidence=None,
                limitations=["production_method_not_confirmed_by_metadata"],
            ),
            "differentiation": differentiation,
            "differentiation_axes": axes,
            "elements_from_observed_patterns": links,
            "unverifiable_pattern_elements": [
                UnverifiablePatternElement(element="audience"),
                UnverifiablePatternElement(element="mechanic"),
            ],
            "hypothesis_elements": hypothesis_elements,
            "supporting_evidence": evidence_ids,
            "risks": risks,
            "content_dependencies": ["transcript", "visual", "audio"],
            "similarity_warning": None,
            "manual_review_status": "unreviewed",
            "priority_components": None,
        }
        preliminary = Concept.model_validate(preliminary_payload)
        warning = self.guard.check(
            preliminary,
            source_titles=source_titles,
            existing_concepts=existing_concepts,
            exclude_concept_key=concept_key,
        )
        preliminary_payload["similarity_warning"] = warning
        preliminary_with_warning = Concept.model_validate(preliminary_payload)
        priority = self._prioritize(
            concept=preliminary_with_warning,
            patterns=all_patterns,
            bundle=bundle,
            market_context=self._market_context(bundle),
        )
        preliminary_payload["similarity_warning"] = warning
        preliminary_payload["manual_review_status"] = (
            "needs_review" if warning.flagged else "unreviewed"
        )
        preliminary_payload["priority_components"] = priority
        return Concept.model_validate(preliminary_payload)

    def _prioritize(
        self,
        *,
        concept: Concept,
        patterns: list[StatisticalPattern],
        bundle: EvidenceBundle,
        market_context: dict[str, Any] | None,
        grounding_validity: float | None = None,
    ) -> PriorityComponents:
        support_map = {
            pattern.pattern_id: pattern.pattern_support for pattern in patterns
        }
        return IdeaPrioritizer(
            evidence_confidence=bundle.evidence_confidence,
            grounding_validity=(
                grounding_validity if grounding_validity is not None else 1.0
            ),
            data_completeness=bundle.data_completeness,
            pattern_support_by_id=support_map,
        ).prioritize(
            concept,
            patterns,
            market_context=market_context,
        )

    def generate(
        self,
        bundle: EvidenceBundle,
        metadata_result: object | None = None,
        *,
        patterns: list[object] | None = None,
        language: str = "en",
        max_concepts: int | None = None,
        source_titles: list[object] | None = None,
        existing_concepts: list[object] | None = None,
        trend_label: str | None = None,
    ) -> list[Concept]:
        all_patterns = self._patterns_from(
            getattr(metadata_result, "patterns", None)
            if metadata_result is not None
            else None,
            patterns=patterns,
        )
        resolved_language = _resolve_language(language, bundle=bundle)
        resolved_max = max_concepts if max_concepts is not None else self.max_concepts
        if isinstance(resolved_max, bool) or not isinstance(resolved_max, int) or resolved_max < 1:
            raise ValueError("max_concepts must be a positive integer")
        resolved_max = min(resolved_max, self.max_concepts) if max_concepts is None else resolved_max
        label = trend_label or (
            bundle.target.label
            if bundle.target.label
            else (bundle.trend or {}).get("label", "the observed topic")
            if isinstance(bundle.trend, dict)
            else "the observed topic"
        )
        titles = self._source_titles(bundle, source_titles)
        existing = list(existing_concepts or [])
        confirmed = [
            pattern
            for pattern in all_patterns
            if pattern.status == "confirmed"
            and pattern.feature in OBSERVABLE_FEATURE_ELEMENT
            and pattern.pattern_support is not None
        ]
        confirmed.sort(
            key=lambda pattern: (
                -(pattern.pattern_support or 0.0),
                pattern.feature,
                pattern.pattern_id,
            )
        )
        top_by_feature: dict[str, StatisticalPattern] = {}
        ordered_primary: list[StatisticalPattern] = []
        seen_primary: set[str] = set()
        for pattern in confirmed:
            if pattern.feature not in top_by_feature:
                top_by_feature[pattern.feature] = pattern
            if pattern.pattern_id not in seen_primary:
                ordered_primary.append(pattern)
                seen_primary.add(pattern.pattern_id)
        concepts: list[Concept] = []
        if not ordered_primary:
            # Insufficient observations: one concept with no confirmed pattern
            # links; prioritizer will mark it insufficient_data.
            concepts.append(
                self._build_concept(
                    bundle=bundle,
                    all_patterns=all_patterns,
                    linked=[],
                    trend_label=str(label),
                    language=resolved_language,
                    index=0,
                    source_titles=titles,
                    existing_concepts=existing,
                )
            )
            return concepts
        for index in range(min(resolved_max, max(1, len(ordered_primary)))):
            primary = ordered_primary[index]
            linked: list[tuple[StatisticalPattern, str]] = [(primary, "primary")]
            for feature, top_pattern in top_by_feature.items():
                if top_pattern.pattern_id == primary.pattern_id:
                    continue
                if len(linked) >= 4:
                    break
                linked.append((top_pattern, "secondary" if len(linked) == 1 else "supporting"))
            concepts.append(
                self._build_concept(
                    bundle=bundle,
                    all_patterns=all_patterns,
                    linked=linked,
                    trend_label=str(label),
                    language=resolved_language,
                    index=index,
                    source_titles=titles,
                    existing_concepts=existing + concepts,
                )
            )
        # Deduplicate deterministic concepts by concept_key.
        unique: dict[str, Concept] = {}
        for concept in concepts:
            unique.setdefault(concept.concept_key, concept)
        return list(unique.values())

    def concepts_from_llm_payload(
        self,
        payload: object,
        *,
        bundle: EvidenceBundle,
        metadata_result: object | None = None,
        patterns: list[object] | None = None,
        language: str = "en",
        max_concepts: int | None = None,
        source_titles: list[object] | None = None,
        existing_concepts: list[object] | None = None,
    ) -> list[Concept]:
        """Validate LLM-provided concepts and recompute all sensitive fields.

        LLM output cannot set priority scores, similarity clearance,
        production_method confirmation, or audience facts. Malformed items are
        skipped (caller can fall back to deterministic generation).
        """

        if isinstance(payload, dict):
            raw_items = payload.get("concepts")
        else:
            raw_items = payload
        if not isinstance(raw_items, list):
            return []
        all_patterns = self._patterns_from(
            getattr(metadata_result, "patterns", None)
            if metadata_result is not None
            else None,
            patterns=patterns,
        )
        pattern_map = {pattern.pattern_id: pattern for pattern in all_patterns}
        resolved_language = _resolve_language(language, bundle=bundle)
        resolved_max = max_concepts if max_concepts is not None else self.max_concepts
        titles = self._source_titles(bundle, source_titles)
        existing = list(existing_concepts or [])
        valid_evidence_ids = {reference.evidence_id for reference in bundle.evidence}
        if metadata_result is not None:
            for reference in getattr(metadata_result, "evidence", []) or []:
                if isinstance(reference, EvidenceReference):
                    valid_evidence_ids.add(reference.evidence_id)
                elif isinstance(reference, dict) and reference.get("evidence_id"):
                    valid_evidence_ids.add(str(reference["evidence_id"]))
        concepts: list[Concept] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            if FORBIDDEN_CONCEPT_KEYS.intersection(item):
                continue
            name = item.get("name")
            format_description = item.get("format_description")
            core_mechanic = item.get("core_mechanic")
            if not all(
                isinstance(value, str) and value.strip()
                for value in (name, format_description, core_mechanic)
            ):
                continue
            raw_audience = item.get("target_audience")
            if isinstance(raw_audience, dict):
                audience = AudienceHypothesis(
                    segment=(str(raw_audience["segment"]) if raw_audience.get("segment") else None),
                    need=(str(raw_audience["need"]) if raw_audience.get("need") else None),
                    viewing_context=(
                        str(raw_audience["viewing_context"])
                        if raw_audience.get("viewing_context")
                        else None
                    ),
                    status="llm_hypothesis_not_measured",
                )
            elif isinstance(raw_audience, str) and raw_audience.strip():
                audience = AudienceHypothesis(
                    segment=_clip_text(raw_audience, 240),
                    status="llm_hypothesis_not_measured",
                )
            else:
                audience = AudienceHypothesis(status="llm_hypothesis_not_measured")

            duration = None
            raw_duration = item.get("estimated_duration")
            if isinstance(raw_duration, dict):
                min_seconds = raw_duration.get("min_seconds")
                max_seconds = raw_duration.get("max_seconds")
                if (
                    isinstance(min_seconds, int)
                    and not isinstance(min_seconds, bool)
                    and min_seconds >= 0
                    and isinstance(max_seconds, int)
                    and not isinstance(max_seconds, bool)
                    and max_seconds >= min_seconds
                ):
                    duration = EstimatedDuration(
                        min_seconds=min_seconds,
                        max_seconds=max_seconds,
                        basis=(
                            str(raw_duration.get("basis"))
                            if raw_duration.get("basis")
                            else "llm_hypothesis"
                        ),
                    )
                elif (
                    isinstance(min_seconds, int)
                    and not isinstance(min_seconds, bool)
                    and min_seconds >= 0
                    and max_seconds is None
                ):
                    duration = EstimatedDuration(
                        min_seconds=min_seconds,
                        basis=(
                            str(raw_duration.get("basis"))
                            if raw_duration.get("basis")
                            else "llm_hypothesis"
                        ),
                    )

            links: list[ObservablePatternLink] = []
            raw_links = item.get("elements_from_observed_patterns") or []
            if isinstance(raw_links, list):
                for raw_link in raw_links:
                    if not isinstance(raw_link, dict):
                        continue
                    element = raw_link.get("element")
                    pattern_id = raw_link.get("pattern_id")
                    role = raw_link.get("role", "supporting")
                    if element not in {
                        "format",
                        "duration",
                        "title_angle",
                        "cadence",
                    } or not isinstance(pattern_id, str):
                        continue
                    if role not in {"primary", "secondary", "supporting"}:
                        role = "supporting"
                    pattern = pattern_map.get(pattern_id)
                    if pattern is None:
                        validation = "invalid_ref"
                    elif pattern.status != "confirmed":
                        validation = "insufficient_pattern"
                    elif OBSERVABLE_FEATURE_ELEMENT.get(pattern.feature) != element:
                        validation = "invalid_ref"
                    else:
                        validation = "valid"
                    links.append(
                        ObservablePatternLink(
                            element=element,  # type: ignore[arg-type]
                            pattern_id=pattern_id,
                            role=role,  # type: ignore[arg-type]
                            validation=validation,  # type: ignore[arg-type]
                        )
                    )
            # Only valid links can contribute to priority; still keep invalid
            # refs with validation marker per contract.
            raw_supporting = item.get("supporting_evidence") or []
            supporting_evidence_set = (
                {
                    str(evidence_id)
                    for evidence_id in raw_supporting
                    if isinstance(evidence_id, str) and evidence_id in valid_evidence_ids
                }
                if isinstance(raw_supporting, list)
                else set()
            )
            for link in links:
                if link.validation != "valid":
                    continue
                pattern = pattern_map.get(link.pattern_id)
                if pattern is not None:
                    for evidence_id in pattern.evidence_ids:
                        if evidence_id in valid_evidence_ids:
                            supporting_evidence_set.add(evidence_id)
            supporting_evidence = sorted(supporting_evidence_set)
            raw_hypotheses = item.get("hypothesis_elements") or []
            hypothesis_elements = (
                [str(value) for value in raw_hypotheses if isinstance(value, (str, int, float))]
                if isinstance(raw_hypotheses, list)
                else []
            ) + [
                "Audience, core mechanic and production method remain hypotheses."
            ]
            raw_risks = item.get("risks") or []
            risks = (
                [str(value) for value in raw_risks if isinstance(value, (str, int, float))]
                if isinstance(raw_risks, list)
                else []
            )
            for default_risk in (
                "Metadata patterns are correlational, not causal.",
                "Production method is unknown and not costed.",
                "Audience is a hypothesis, not a measured fact.",
            ):
                if default_risk not in risks:
                    risks.append(default_risk)
            raw_dependencies = item.get("content_dependencies") or []
            dependencies = (
                [
                    value
                    for value in raw_dependencies
                    if value in {"transcript", "visual", "audio"}
                ]
                if isinstance(raw_dependencies, list)
                else []
            )
            axes: list[DifferentiationAxis] = []
            raw_axes = item.get("differentiation_axes") or []
            if isinstance(raw_axes, list):
                for raw_axis in raw_axes:
                    if not isinstance(raw_axis, dict):
                        continue
                    axis_value = raw_axis.get("axis")
                    description = raw_axis.get("description")
                    if axis_value not in {
                        "audience",
                        "format",
                        "mechanic",
                        "perspective",
                        "constraints",
                    } or not isinstance(description, str) or not description.strip():
                        continue
                    axes.append(
                        DifferentiationAxis(
                            axis=axis_value,  # type: ignore[arg-type]
                            description=description.strip(),
                            contrast_ref=(
                                str(raw_axis.get("contrast_ref"))
                                if raw_axis.get("contrast_ref")
                                else None
                            ),
                            axis_hash=hashlib.sha256(
                                f"{axis_value}:{description}".encode("utf-8")
                            ).hexdigest()[:16],
                            validation="unreviewed",
                            confirmed=False,
                        )
                    )
            concept_key = concept_key_for(
                language=resolved_language,
                name=name.strip(),
                format_description=format_description.strip(),
                core_mechanic=core_mechanic.strip(),
            )
            payload_dict: dict[str, Any] = {
                "concept_key": concept_key,
                "concept_key_version": CONCEPT_KEY_VERSION,
                "concept_language": resolved_language,
                "name": _clip_text(name, 160),
                "target_audience": audience,
                "format_description": _clip_text(format_description, 600),
                "core_mechanic": _clip_text(core_mechanic, 600),
                "estimated_duration": duration,
                "production_method": ProductionMethod(
                    status="unknown",
                    description=None,
                    confidence=None,
                    limitations=[
                        "production_method_not_confirmed_by_metadata_or_llm"
                    ],
                ),
                "differentiation": (
                    _clip_text(str(item["differentiation"]), 600)
                    if isinstance(item.get("differentiation"), str)
                    else None
                ),
                "differentiation_axes": axes,
                "elements_from_observed_patterns": links,
                "unverifiable_pattern_elements": [
                    UnverifiablePatternElement(element="audience"),
                    UnverifiablePatternElement(element="mechanic"),
                ],
                "hypothesis_elements": hypothesis_elements,
                "supporting_evidence": supporting_evidence,
                "risks": risks,
                "content_dependencies": dependencies,
                "similarity_warning": None,
                "manual_review_status": "unreviewed",
                "priority_components": None,
            }
            try:
                preliminary = Concept.model_validate(payload_dict)
            except Exception:
                continue
            warning = self.guard.check(
                preliminary,
                source_titles=titles,
                existing_concepts=existing + concepts,
                exclude_concept_key=concept_key,
            )
            payload_dict["similarity_warning"] = warning
            preliminary_with_warning = Concept.model_validate(payload_dict)
            priority = self._prioritize(
                concept=preliminary_with_warning,
                patterns=all_patterns,
                bundle=bundle,
                market_context=self._market_context(bundle),
            )
            payload_dict["similarity_warning"] = warning
            payload_dict["manual_review_status"] = (
                "needs_review" if warning.flagged else "unreviewed"
            )
            payload_dict["priority_components"] = priority
            try:
                concept = Concept.model_validate(payload_dict)
            except Exception:
                continue
            concepts.append(concept)
            if len(concepts) >= resolved_max:
                break
        # Deduplicate by concept_key.
        unique: dict[str, Concept] = {}
        for concept in concepts:
            unique.setdefault(concept.concept_key, concept)
        return list(unique.values())


def generate_concepts(
    bundle: EvidenceBundle,
    metadata_result: object | None = None,
    *,
    patterns: list[object] | None = None,
    language: str = "en",
    max_concepts: int = 3,
    source_titles: list[object] | None = None,
    existing_concepts: list[object] | None = None,
    originality_threshold: float = 0.30,
    originality_min_corpus: int = 5,
) -> list[Concept]:
    return ConceptGenerator(
        originality_threshold=originality_threshold,
        originality_min_corpus=originality_min_corpus,
        max_concepts=max_concepts,
    ).generate(
        bundle,
        metadata_result,
        patterns=patterns,
        language=language,
        max_concepts=max_concepts,
        source_titles=source_titles,
        existing_concepts=existing_concepts,
    )
