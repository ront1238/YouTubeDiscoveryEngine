from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from discovery.ai.contracts import AnalysisResult, Concept


def _result_payload(
    result: AnalysisResult | dict[str, Any],
    *,
    concepts: list[Concept | dict[str, Any]] | None = None,
    token_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if isinstance(result, AnalysisResult):
        payload = result.model_dump(mode="json")
    else:
        payload = dict(result)
    if concepts is not None:
        payload["concepts"] = [
            concept.model_dump(mode="json")
            if isinstance(concept, Concept)
            else dict(concept)
            for concept in concepts
        ]
    if token_usage is not None:
        payload["token_usage"] = dict(token_usage)
    payload.setdefault("export_format", "stage6-report-v1")
    return payload


def render_json(
    result: AnalysisResult | dict[str, Any],
    *,
    concepts: list[Concept | dict[str, Any]] | None = None,
    token_usage: dict[str, Any] | None = None,
) -> str:
    payload = _result_payload(result, concepts=concepts, token_usage=token_usage)
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False, default=str)


def _confidence_text(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float):
        return f"{value:.4f}"
    if value is None:
        return "NULL"
    return str(value)


def _bullet_list(items: list[str], *, empty: str = "None.") -> list[str]:
    if not items:
        return [f"- {empty}"]
    return [f"- {item}" for item in items]


def render_markdown(
    result: AnalysisResult | dict[str, Any],
    *,
    concepts: list[Concept | dict[str, Any]] | None = None,
    token_usage: dict[str, Any] | None = None,
) -> str:
    payload = _result_payload(result, concepts=concepts, token_usage=token_usage)
    target = payload.get("target") or {}
    lines: list[str] = []
    lines.append(f"# Stage 6 AI Analyst Report: {target.get('label') or target.get('key')}")
    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append(str(payload.get("summary") or ""))
    lines.append("")

    model_metadata = payload.get("model_metadata") or {}
    provenance = payload.get("provenance") or {}
    mode = model_metadata.get("mode") or "deterministic"
    if mode == "hybrid" or model_metadata.get("llm_used"):
        mode_text = (
            f"hybrid (deterministic analysis + grounded LLM interpretation; "
            f"provider={model_metadata.get('provider') or provenance.get('provider') or 'n/a'}, "
            f"model={model_metadata.get('model') or provenance.get('model') or 'n/a'})"
        )
    else:
        mode_text = "deterministic (no LLM was used)"
    lines.append("## Analysis Metadata")
    lines.append("")
    lines.append(f"- Mode: {mode_text}")
    lines.append(f"- Analysis ID: {payload.get('analysis_id')}")
    lines.append(f"- Analysis type: {payload.get('analysis_type')}")
    lines.append(f"- Status: {payload.get('status')}")
    lines.append(f"- Target: {target.get('type')} `{target.get('id')}` ({target.get('key')})")
    lines.append(f"- as_of: {payload.get('as_of')}")
    lines.append(f"- calculated_at: {payload.get('calculated_at')}")
    lines.append(f"- schema_version: {payload.get('schema_version')}")
    lines.append(
        f"- algorithm_version: {payload.get('algorithm_version') or provenance.get('algorithm_version') or model_metadata.get('algorithm_version')}"
    )
    lines.append(f"- evidence_fingerprint: `{payload.get('evidence_fingerprint')}`")
    if model_metadata.get("prompt_version") or provenance.get("prompt_version"):
        lines.append(
            f"- prompt_version: {model_metadata.get('prompt_version') or provenance.get('prompt_version')}"
        )
    if token_usage:
        lines.append(
            "- token usage: "
            f"requests={token_usage.get('requests', token_usage.get('requests_used', 'n/a'))}, "
            f"input_tokens={token_usage.get('input_tokens', token_usage.get('input_tokens_used', 'n/a'))}, "
            f"output_tokens={token_usage.get('output_tokens', token_usage.get('output_tokens_used', 'n/a'))}, "
            f"cost={token_usage.get('cost', token_usage.get('cost_used', 'n/a'))}, "
            f"cost_status={token_usage.get('cost_status', 'n/a')}"
        )
    elif model_metadata.get("token_usage"):
        lines.append(f"- token usage: {model_metadata.get('token_usage')}")
    lines.append("")

    confidence = payload.get("confidence") or {}
    lines.append("## Confidence")
    lines.append("")
    evidence_conf = confidence.get("evidence_confidence") or {}
    pattern_conf = confidence.get("pattern_support") or {}
    grounding = confidence.get("grounding_validity") or {}
    lines.append(
        f"- Evidence Confidence: {_confidence_text(evidence_conf.get('value'))} "
        f"({evidence_conf.get('qualitative') or 'n/a'})"
    )
    lines.append(
        f"- Pattern Support: {_confidence_text(pattern_conf.get('value'))} "
        f"({pattern_conf.get('qualitative') or 'n/a'})"
    )
    lines.append(
        f"- Grounding Validity: {_confidence_text(grounding.get('value'))} "
        f"(verified={grounding.get('verified_claims', 0)}, "
        f"unverified={grounding.get('unverified_claims', 0)}, "
        f"invalid={grounding.get('invalid_claims', 0)}, "
        f"total={grounding.get('total_claims', 0)})"
    )
    lines.append(
        f"- Summary qualitative confidence: {confidence.get('summary_qualitative', 'low')}"
    )
    for record in confidence.get("hypothesis_confidence") or []:
        lines.append(
            f"- Hypothesis `{record.get('claim_id')}` confidence: "
            f"{_confidence_text(record.get('value'))} ({record.get('qualitative') or 'n/a'})"
        )
    lines.append("")

    lines.append("## Observed Facts")
    lines.append("")
    observed = payload.get("observed_facts") or []
    if not observed:
        lines.append("- None.")
    for claim in observed:
        lines.append(
            f"- **{claim.get('claim_id')}** [{claim.get('grounding_status')}; "
            f"validity={_confidence_text(claim.get('grounding_validity'))}]: "
            f"{claim.get('statement')}"
        )
        if claim.get("evidence_ids"):
            lines.append(f"  - evidence: {', '.join(map(str, claim['evidence_ids']))}")
    lines.append("")

    lines.append("## Statistical Patterns")
    lines.append("")
    patterns = payload.get("statistical_patterns") or []
    if not patterns:
        lines.append("- None.")
    for pattern in patterns:
        lines.append(
            f"- **{pattern.get('pattern_id')}** ({pattern.get('status')}): "
            f"{pattern.get('statement')}"
        )
        lines.append(
            f"  - feature={pattern.get('feature')}, n={pattern.get('n')}, "
            f"k={pattern.get('k')}, supporting_channels={pattern.get('supporting_channels')}, "
            f"group_rate={_confidence_text(pattern.get('group_rate'))}, "
            f"baseline_rate={_confidence_text(pattern.get('baseline_rate'))}, "
            f"lift={_confidence_text(pattern.get('lift'))}, "
            f"pattern_support={_confidence_text(pattern.get('pattern_support'))}; "
            f"grounding={pattern.get('grounding_status')}"
        )
        if pattern.get("limitations"):
            lines.append("  - limitations: " + "; ".join(map(str, pattern["limitations"])))
    lines.append("")

    lines.append("## Hypotheses")
    lines.append("")
    hypotheses = payload.get("hypotheses") or []
    if not hypotheses:
        lines.append("- None.")
    for hypothesis in hypotheses:
        lines.append(
            f"- **{hypothesis.get('claim_id')}** "
            f"[{hypothesis.get('grounding_status')}; unverified explanation]: "
            f"{hypothesis.get('statement')}"
        )
        if hypothesis.get("hypothesis_confidence") is not None:
            lines.append(
                f"  - hypothesis_confidence={_confidence_text(hypothesis.get('hypothesis_confidence'))}"
            )
        if hypothesis.get("alternative_explanations"):
            lines.append(
                "  - alternative explanations: "
                + "; ".join(map(str, hypothesis["alternative_explanations"]))
            )
        lines.append(
            "  - evidence: " + (", ".join(map(str, hypothesis.get("evidence_ids") or [])) or "none")
        )
    lines.append("")

    lines.append("## Recommendations")
    lines.append("")
    recommendations = payload.get("recommendations") or []
    if not recommendations:
        lines.append("- None.")
    for recommendation in recommendations:
        lines.append(
            f"- **{recommendation.get('claim_id')}** "
            f"[{recommendation.get('grounding_status')}]: {recommendation.get('statement')}"
        )
        if recommendation.get("rationale"):
            lines.append(f"  - rationale: {recommendation.get('rationale')}")
        lines.append(
            "  - evidence: "
            + (", ".join(map(str, recommendation.get("evidence_ids") or [])) or "none")
        )
    lines.append("")

    lines.append("## Generated Concepts and Priorities")
    lines.append("")
    concept_items = payload.get("concepts")
    if concept_items is None:
        concept_items = []
        for ref in payload.get("generated_concepts") or []:
            priority = ref.get("priority_snapshot") or {}
            warning = ref.get("similarity_warning_snapshot") or {}
            concept_items.append(
                {
                    "concept_key": ref.get("concept_key"),
                    "concept_language": ref.get("concept_language"),
                    "priority_components": priority,
                    "similarity_warning": warning,
                    "summary_ref_only": True,
                }
            )
    if not concept_items:
        lines.append("- No concepts were generated.")
    for concept in concept_items:
        lines.append(f"### {concept.get('name') or concept.get('concept_key')}")
        lines.append("")
        lines.append(f"- concept_key: `{concept.get('concept_key')}`")
        lines.append(f"- language: {concept.get('concept_language')}")
        if concept.get("summary_ref_only"):
            priority = concept.get("priority_components") or {}
            warning = concept.get("similarity_warning") or {}
            lines.append(
                f"- priority: category={priority.get('priority_category')}, "
                f"score={_confidence_text(priority.get('priority_score'))}, "
                f"confidence={_confidence_text(priority.get('priority_confidence'))}, "
                f"coverage={_confidence_text(priority.get('criterion_coverage'))}, "
                f"audience_fit={_confidence_text(priority.get('audience_fit'))}"
            )
            lines.append(
                f"- similarity warning: flagged={warning.get('flagged')}, "
                f"requires_manual_review={warning.get('requires_manual_review')}, "
                f"threshold={warning.get('threshold')}, corpus_size={warning.get('corpus_size')}"
            )
            lines.append("")
            continue
        lines.append(f"- format_description: {concept.get('format_description')}")
        lines.append(f"- core_mechanic: {concept.get('core_mechanic')}")
        audience = concept.get("target_audience")
        if isinstance(audience, dict):
            lines.append(
                f"- target_audience_hypothesis: {audience.get('segment') or 'n/a'} "
                f"(status={audience.get('status')})"
            )
        duration = concept.get("estimated_duration")
        if isinstance(duration, dict):
            lines.append(
                f"- estimated_duration: {duration.get('min_seconds')}..{duration.get('max_seconds')} s "
                f"(basis={duration.get('basis')})"
            )
        production = concept.get("production_method") or {}
        lines.append(
            f"- production_method: status={production.get('status')} "
            f"(description={production.get('description')})"
        )
        lines.append(f"- differentiation: {concept.get('differentiation')}")
        links = concept.get("elements_from_observed_patterns") or []
        if links:
            lines.append(
                "- observed pattern links: "
                + "; ".join(
                    f"{link.get('element')}->{link.get('pattern_id')} "
                    f"({link.get('role')}, {link.get('validation')})"
                    for link in links
                )
            )
        if concept.get("hypothesis_elements"):
            lines.append(
                "- hypothesis elements: " + "; ".join(map(str, concept["hypothesis_elements"]))
            )
        if concept.get("supporting_evidence"):
            lines.append(
                "- supporting evidence: "
                + ", ".join(map(str, concept["supporting_evidence"]))
            )
        if concept.get("risks"):
            lines.append("- risks: " + "; ".join(map(str, concept["risks"])))
        if concept.get("content_dependencies"):
            lines.append(
                "- content dependencies: "
                + ", ".join(map(str, concept["content_dependencies"]))
            )
        priority = concept.get("priority_components") or {}
        lines.append(
            f"- priority: category={priority.get('priority_category')}, "
            f"score={_confidence_text(priority.get('priority_score'))}, "
            f"confidence={_confidence_text(priority.get('priority_confidence'))}, "
            f"qualitative={priority.get('priority_qualitative_confidence')}, "
            f"criterion_coverage={_confidence_text(priority.get('criterion_coverage'))}, "
            f"audience_fit={_confidence_text(priority.get('audience_fit'))}"
        )
        lines.append(
            f"  - components: pattern_alignment={_confidence_text(priority.get('pattern_alignment'))}, "
            f"pattern_quality={_confidence_text(priority.get('pattern_quality'))}, "
            f"originality_differentiation={_confidence_text(priority.get('originality_differentiation'))}, "
            f"evidence_quality={_confidence_text(priority.get('evidence_quality'))}, "
            f"uncertainty_data_gaps={_confidence_text(priority.get('uncertainty_data_gaps'))}"
        )
        if priority.get("market_context"):
            lines.append(
                f"  - market_context (Stage 5 only, not in priority score): {priority.get('market_context')}"
            )
        warning = concept.get("similarity_warning") or {}
        lines.append(
            f"- similarity warning: flagged={warning.get('flagged')}, "
            f"requires_manual_review={warning.get('requires_manual_review')}, "
            f"threshold={warning.get('threshold')}, corpus_size={warning.get('corpus_size')}, "
            f"matches={len(warning.get('matches') or [])}"
        )
        for match in warning.get("matches") or []:
            lines.append(
                f"  - match {match.get('source_video_id')}: "
                f"overlap={_confidence_text(match.get('overlap_ratio'))}"
            )
        for note in warning.get("notes") or []:
            lines.append(f"  - note: {note}")
        lines.append("")

    lines.append("## Evidence")
    lines.append("")
    evidence = payload.get("evidence") or []
    if not evidence:
        lines.append("- None.")
    for reference in evidence:
        lines.append(
            f"- `{reference.get('evidence_id')}` type={reference.get('evidence_type')} "
            f"source={reference.get('source')} unit={reference.get('unit')} "
            f"video_ids={reference.get('video_ids') or []} snapshot_ids={reference.get('snapshot_ids') or []}"
        )
    lines.append("")

    lines.append("## Limitations")
    lines.append("")
    lines.extend(_bullet_list([str(item) for item in payload.get("limitations") or []]))
    lines.append("")

    lines.append("## Data Sources")
    lines.append("")
    lines.append(f"- evidence_fingerprint: `{payload.get('evidence_fingerprint')}`")
    lines.append(f"- provenance: {json.dumps(provenance, ensure_ascii=False, default=str)}")
    lines.append(f"- model_metadata: {json.dumps(model_metadata, ensure_ascii=False, default=str)}")
    lines.append("")
    return "\n".join(lines)


def export_report(
    result: AnalysisResult | dict[str, Any],
    *,
    fmt: str = "json",
    output_path: str | Path | None = None,
    concepts: list[Concept | dict[str, Any]] | None = None,
    token_usage: dict[str, Any] | None = None,
) -> str:
    normalized = fmt.lower()
    if normalized == "json":
        content = render_json(result, concepts=concepts, token_usage=token_usage)
    elif normalized in {"markdown", "md"}:
        content = render_markdown(result, concepts=concepts, token_usage=token_usage)
    else:
        raise ValueError("export format must be json or markdown")
    if output_path is not None:
        path = Path(output_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return content
