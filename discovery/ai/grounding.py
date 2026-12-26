from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from discovery.ai.confidence import build_grounding_confidence, qualitative_from_value
from discovery.ai.contracts import (
    Claim,
    EvidenceBundle,
    EvidenceReference,
    GroundingConfidence,
    GROUNDING_VALIDITY_BY_STATUS,
)

OBSERVED_FACT_EVIDENCE_TYPES = frozenset(
    {
        "trend_summary",
        "trend_metric",
        "trend_window",
        "opportunity_summary",
        "opportunity_score_history",
        "video_metadata",
        "video_stat",
        "channel_snapshot",
        "channel_metadata",
        "independent_channels_summary",
        "data_completeness",
        "metadata_summary",
        "metadata_distribution",
        "analytics_metric",
    }
)
PATTERN_EVIDENCE_TYPES = frozenset(
    {
        "pattern_metric",
        "metadata_pattern",
        "statistical_pattern",
        "video_metadata",
        "video_stat",
        "metadata_summary",
    }
)

_NUMBER_RE = re.compile(
    r"(?<![\w])(?P<number>\d+(?:[.,]\d+)?)(?![\w])\s*(?P<percent>%|percent|процент[а-я]*)?",
    re.IGNORECASE,
)

_UNIT_FAMILY_TERMS: dict[str, tuple[str, ...]] = {
    "views": (
        "view",
        "views",
        "view_count",
        "views_count",
        "просмотр",
        "просмотры",
        "просмотров",
        "просмотрам",
        "просмотра",
        "просмотрах",
    ),
    "subscribers": (
        "subscriber",
        "subscribers",
        "subscriber_count",
        "subs",
        "подписчик",
        "подписчики",
        "подписчиков",
        "подписчикам",
        "подписчика",
    ),
    "audience": (
        "audience",
        "аудитория",
        "аудитории",
        "аудиторию",
        "аудиторией",
    ),
    "revenue": (
        "revenue",
        "income",
        "earnings",
        "profit",
        "usd",
        "eur",
        "rub",
        "rubles",
        "доход",
        "доходы",
        "выручка",
        "выручки",
        "заработок",
        "прибыль",
    ),
    "views_growth": (
        "view_growth",
        "views_growth",
        "view growth",
        "рост просмотров",
        "прирост просмотров",
    ),
    "subscribers_growth": (
        "subscriber_growth",
        "subscribers_growth",
        "subscriber growth",
        "рост подписчиков",
        "прирост подписчиков",
    ),
}
_HIGH_STAKES_FAMILIES = frozenset(
    {"views", "subscribers", "audience", "revenue", "views_growth", "subscribers_growth"}
)
_FAMILY_ALIASES = {
    "view": "views",
    "views": "views",
    "view_count": "views",
    "views_count": "views",
    "view_growth": "views_growth",
    "views_growth": "views_growth",
    "subscriber": "subscribers",
    "subscribers": "subscribers",
    "subscriber_count": "subscribers",
    "subscriber_growth": "subscribers_growth",
    "subscribers_growth": "subscribers_growth",
    "audience": "audience",
    "revenue": "revenue",
    "income": "revenue",
    "currency": "revenue",
}


@dataclass(slots=True)
class GroundingOutcome:
    claims: list[Claim]
    rejected_claims: list[dict[str, object]]
    grounding_validity: GroundingConfidence
    validation: dict[str, object] = field(default_factory=dict)


def _normalize_unit(unit: object) -> str | None:
    if not isinstance(unit, str):
        return None
    cleaned = unit.strip().lower().replace("-", "_").replace(" ", "_")
    return cleaned or None


def _unit_family(unit: object) -> str | None:
    normalized = _normalize_unit(unit)
    if normalized is None:
        return None
    direct = _FAMILY_ALIASES.get(normalized)
    if direct is not None:
        return direct
    for family, terms in _UNIT_FAMILY_TERMS.items():
        for term in terms:
            normalized_term = term.replace(" ", "_")
            if normalized == normalized_term or normalized_term in normalized:
                return family
    if normalized in {"percent", "percentage", "ratio", "score", "index", "tokens", "count", "seconds", "days"}:
        return None
    return None


def _statement_families(statement: str) -> set[str]:
    lowered = statement.lower().replace("ё", "е")
    families: set[str] = set()
    for family, terms in _UNIT_FAMILY_TERMS.items():
        for term in terms:
            term_lower = term.lower().replace("ё", "е")
            if " " in term_lower:
                if term_lower in lowered:
                    families.add(family)
                continue
            if re.search(rf"(?<![\w]){re.escape(term_lower)}(?![\w])", lowered):
                families.add(family)
                break
    # "views growth" / "рост просмотров" also mentions views; require exact
    # growth family match to take precedence when both are present.
    if "views_growth" in families and "views" in families:
        pass
    if "subscribers_growth" in families and "subscribers" in families:
        pass
    return families


def _extract_field_value(value: object, field_name: str | None) -> object:
    if field_name is None:
        return value
    current = value
    for part in str(field_name).split("."):
        if isinstance(current, dict):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            if index < 0 or index >= len(current):
                return _MISSING
            current = current[index]
        else:
            return _MISSING
    return current


_MISSING = object()


def _numbers_equal(left: object, right: object) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        a = float(left)
        b = float(right)
        if not (math.isfinite(a) and math.isfinite(b)):
            return False
        return abs(a - b) <= max(1e-6, 1e-6 * max(abs(a), abs(b)))
    if isinstance(left, str) and isinstance(right, str):
        return left.strip() == right.strip()
    return left == right


def _collect_numeric_values(value: object) -> list[float]:
    numbers: list[float] = []
    if isinstance(value, bool):
        return numbers
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)):
            numbers.append(float(value))
        return numbers
    if isinstance(value, dict):
        for item in value.values():
            numbers.extend(_collect_numeric_values(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            numbers.extend(_collect_numeric_values(item))
    return numbers


class GroundingEngine:
    """Deterministic claim grounding/validation.

    Grounding status and validity are always recomputed here. A status supplied
    by an LLM or caller is ignored; invalid claims remain in the list but are
    reported in ``rejected_claims`` and excluded from projected lists by the
    caller.
    """

    def __init__(self, bundle: EvidenceBundle) -> None:
        self.bundle = bundle
        self.evidence_by_id: dict[str, EvidenceReference] = {
            reference.evidence_id: reference for reference in bundle.evidence
        }

    def _evaluate_claim(
        self, claim: Claim, *, source: str
    ) -> tuple[str, list[str]]:
        reasons: list[str] = []
        evidence_ids = list(claim.evidence_ids)
        if not evidence_ids:
            return "invalid_grounding", ["missing_evidence_ids"]
        references: list[EvidenceReference] = []
        for evidence_id in evidence_ids:
            reference = self.evidence_by_id.get(evidence_id)
            if reference is None:
                reasons.append(f"evidence_not_found:{evidence_id}")
            else:
                references.append(reference)
        if reasons:
            return "invalid_grounding", reasons

        if claim.claim_type == "observed_fact":
            for reference in references:
                if reference.evidence_type in {
                    "pattern_metric",
                    "metadata_pattern",
                    "statistical_pattern",
                    "hypothesis",
                    "recommendation",
                } or "pattern" in reference.evidence_type.lower():
                    reasons.append(
                        f"source_type_mismatch:{reference.evidence_id}:{reference.evidence_type}"
                    )
        elif claim.claim_type == "statistical_pattern":
            for reference in references:
                if reference.evidence_type not in PATTERN_EVIDENCE_TYPES and "pattern" not in reference.evidence_type.lower():
                    reasons.append(
                        f"source_type_mismatch:{reference.evidence_id}:{reference.evidence_type}"
                    )

        binding_checks: list[tuple[EvidenceReference, dict[str, Any], object]] = []
        for binding in claim.bindings:
            if not isinstance(binding, dict):
                reasons.append("invalid_binding")
                continue
            evidence_id = binding.get("evidence_id")
            if not isinstance(evidence_id, str) or not evidence_id:
                reasons.append("binding_missing_evidence_id")
                continue
            reference = self.evidence_by_id.get(evidence_id)
            if reference is None:
                reasons.append(f"binding_evidence_not_found:{evidence_id}")
                continue
            field_name = binding.get("field")
            value = binding.get("value", _MISSING)
            if value is not _MISSING:
                actual = _extract_field_value(reference.value, field_name)
                if actual is _MISSING:
                    reasons.append(
                        f"binding_field_not_found:{evidence_id}:{field_name}"
                    )
                elif not _numbers_equal(value, actual):
                    reasons.append(
                        f"numeric_mismatch:{evidence_id}:{field_name}"
                    )
                binding_checks.append((reference, binding, actual))
            else:
                binding_checks.append((reference, binding, _MISSING))
            binding_unit = _normalize_unit(binding.get("unit"))
            evidence_unit = _normalize_unit(reference.unit)
            if binding_unit and evidence_unit and binding_unit != evidence_unit:
                reasons.append(
                    f"unit_mismatch:{evidence_id}:{binding_unit}!={evidence_unit}"
                )
            if binding_unit and evidence_unit is None and _unit_family(binding_unit):
                reasons.append(f"binding_unit_not_in_evidence:{evidence_id}")

        # Semantic unit substitution check: e.g. evidence about views cannot
        # support a statement about audience/subscribers growth.
        statement_families = _statement_families(claim.statement)
        high_stakes_statement = statement_families & _HIGH_STAKES_FAMILIES
        if high_stakes_statement:
            reference_units = [
                _unit_family(reference.unit) for reference in references
            ]
            reference_units = [unit for unit in reference_units if unit is not None]
            high_stakes_reference = [
                unit for unit in reference_units if unit in _HIGH_STAKES_FAMILIES
            ]
            for mentioned in high_stakes_statement:
                if high_stakes_reference:
                    if not self._unit_compatible(mentioned, high_stakes_reference):
                        reasons.append(
                            f"semantic_unit_substitution:{mentioned}"
                        )
                else:
                    # A high-stakes audience/views/revenue statement cannot be
                    # grounded in generic score/ratio evidence without a matching
                    # metric unit: that would silently substitute meaning.
                    reasons.append(f"semantic_unit_unavailable:{mentioned}")

        # Numeric tokens in the statement must be backed by bound evidence.
        numeric_values: list[float] = []
        for reference in references:
            numeric_values.extend(_collect_numeric_values(reference.value))
        for _reference, binding, actual in binding_checks:
            value = binding.get("value", _MISSING)
            if value is not _MISSING:
                numeric_values.extend(_collect_numeric_values(value))
            elif actual is not _MISSING:
                numeric_values.extend(_collect_numeric_values(actual))
        for match in _NUMBER_RE.finditer(claim.statement):
            textual = match.group("number").replace(",", ".")
            try:
                number = float(textual)
            except ValueError:
                continue
            is_percent = bool(match.group("percent"))
            supported = False
            for candidate in numeric_values:
                if _numbers_equal(number, candidate):
                    supported = True
                    break
                if is_percent and _numbers_equal(number / 100.0, candidate):
                    supported = True
                    break
            if is_percent and not supported:
                for candidate in numeric_values:
                    if _numbers_equal(number, candidate * 100.0):
                        supported = True
                        break
            if not supported:
                reasons.append(f"unsupported_number_in_statement:{textual}")
                break

        if reasons:
            return "invalid_grounding", reasons

        if claim.claim_type == "hypothesis":
            return "unverified_claim", ["hypothesis_is_not_confirmed_fact"]

        if claim.claim_type in {"observed_fact", "statistical_pattern"}:
            if not claim.bindings:
                return "unverified_claim", ["no_explicit_bindings"]
            if source == "llm":
                # An LLM claim is accepted as verified only if every piece of
                # evidence was explicitly bound and matched above.
                bound_ids = {
                    binding.get("evidence_id")
                    for binding in claim.bindings
                    if isinstance(binding, dict)
                }
                if not set(evidence_ids).issubset(bound_ids):
                    return "unverified_claim", ["llm_evidence_not_fully_bound"]
            return "verified", []

        if claim.claim_type == "recommendation":
            if claim.bindings:
                return "verified", []
            if source == "llm":
                return "unverified_claim", ["llm_recommendation_without_bindings"]
            return "verified", []

        return "unverified_claim", ["unknown_claim_type"]

    @staticmethod
    def _unit_compatible(statement_family: str, evidence_families: list[str]) -> bool:
        if statement_family in evidence_families:
            return True
        # "audience" must never be inferred from views/subscribers metrics alone.
        if statement_family == "audience":
            return False
        if statement_family == "views" and "views_growth" in evidence_families:
            return True
        if statement_family == "views_growth" and "views" in evidence_families:
            return True
        if statement_family == "subscribers" and "subscribers_growth" in evidence_families:
            return True
        if statement_family == "subscribers_growth" and "subscribers" in evidence_families:
            return True
        return False

    def validate_claims(
        self, claims: list[Claim], *, source: str = "deterministic"
    ) -> GroundingOutcome:
        if source not in {"deterministic", "llm"}:
            raise ValueError("source must be deterministic or llm")
        validated: list[Claim] = []
        rejected: list[dict[str, object]] = []
        seen_ids: set[str] = set()
        for claim in claims:
            if not isinstance(claim, Claim):
                raise ValueError("claims must contain Claim instances")
            if claim.claim_id in seen_ids:
                raise ValueError(f"duplicate claim_id: {claim.claim_id}")
            seen_ids.add(claim.claim_id)
            status, reasons = self._evaluate_claim(claim, source=source)
            payload = claim.model_dump()
            payload["grounding_status"] = status
            payload["grounding_validity"] = GROUNDING_VALIDITY_BY_STATUS[status]
            if source == "llm":
                # LLM-supplied confidence/qualitative confidence/grounding are
                # never trusted; recompute claim confidence conservatively from
                # the bundle evidence confidence and engine grounding result.
                base_confidence = (
                    float(self.bundle.evidence_confidence)
                    if self.bundle.evidence_confidence is not None
                    else 0.5
                )
                recomputed = round(
                    max(0.0, min(1.0, base_confidence))
                    * GROUNDING_VALIDITY_BY_STATUS[status],
                    6,
                )
                payload["confidence"] = recomputed
                payload["confidence_qualitative"] = qualitative_from_value(recomputed)
            updated = type(claim).model_validate(payload)
            validated.append(updated)
            if status == "invalid_grounding":
                rejected.append(
                    {
                        "claim_id": claim.claim_id,
                        "claim_type": claim.claim_type,
                        "grounding_status": status,
                        "reason": reasons[0] if reasons else "invalid_grounding",
                        "reasons": reasons,
                    }
                )
        grounding = build_grounding_confidence(validated)
        return GroundingOutcome(
            claims=validated,
            rejected_claims=rejected,
            grounding_validity=grounding,
            validation={
                "grounding": {
                    "rejected_claims": rejected,
                    "source": source,
                }
            },
        )
