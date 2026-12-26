from __future__ import annotations

from discovery.opportunities.config import (
    OPPORTUNITY_ALGORITHM_VERSION,
    OPPORTUNITY_COMPONENTS,
    POTENTIAL_COMPONENTS,
    OpportunityConfig,
)
from discovery.opportunities.types import ComponentResult
from discovery.opportunities.utils import as_float, as_int, normalized_weights, r


def classify_opportunity(
    score: float | None,
    confidence: float,
    config: OpportunityConfig,
    *,
    component_coverage: float = 1.0,
) -> str:
    if score is None or confidence < config.insufficient_confidence_threshold:
        return "insufficient_data"
    full_coverage = component_coverage >= 1.0 - 1e-9
    if (
        score >= config.exceptional_min_score
        and confidence >= config.exceptional_min_confidence
        and (
            full_coverage or not config.exceptional_requires_full_coverage
        )
    ):
        return "exceptional"
    if score >= config.high_min_score and confidence >= config.high_min_confidence:
        return "high"
    if (
        score >= config.moderate_min_score
        and confidence >= config.moderate_min_confidence
    ):
        return "moderate"
    return "low"


def _collect_limitations(
    components: dict[str, ComponentResult],
    missing_components: list[str],
    missing_reasons: dict[str, str],
    confidence_caps: list[dict[str, object]],
    extra_limitations: list[str],
    *,
    coverage_cap_applied: bool = False,
    component_coverage: float = 1.0,
) -> list[str]:
    limitations: list[str] = []
    for name in OPPORTUNITY_COMPONENTS:
        component = components.get(name)
        if component is None:
            continue
        raw_limitations = component.details.get("limitations")
        if isinstance(raw_limitations, list):
            limitations.extend(str(item) for item in raw_limitations)
    for name in missing_components:
        reason = missing_reasons.get(name)
        if reason:
            limitations.append(f"missing_{name}:{reason}")
    for cap in confidence_caps:
        reason = str(cap.get("reason") or "")
        if reason:
            limitations.append(f"confidence_cap:{reason}")
    if component_coverage < 1.0 - 1e-9:
        limitations.append(
            f"component_weight_coverage:{round(component_coverage, 4)}"
        )
    if coverage_cap_applied:
        limitations.append("component_coverage_score_cap_applied")
    limitations.extend(str(item) for item in extra_limitations)
    return list(dict.fromkeys(limitations))


def _build_signals(
    components: dict[str, ComponentResult],
    *,
    score: float | None,
    potential_score: float | None,
    potential_score_is_confirmed: bool,
    confidence: float,
    category: str,
    confidence_cap_applied: bool,
    coverage_cap_applied: bool,
    missing_components: list[str],
    missing_reasons: dict[str, str],
    config: OpportunityConfig,
) -> tuple[list[str], list[str], list[str]]:
    positive: list[str] = []
    negative: list[str] = []
    unavailable: list[str] = []

    def add(target: list[str], condition: bool, text: str) -> None:
        if condition and text not in target:
            target.append(text)

    momentum = components.get("trend_momentum")
    momentum_score = momentum.score if momentum else None
    if momentum_score is not None and momentum_score >= 60:
        add(positive, True, "positive_trend_momentum")
    if momentum_score is not None and momentum_score < 45:
        add(negative, True, "weak_or_negative_momentum")
    if momentum:
        subscores = momentum.details.get("subscores") or {}
        if isinstance(subscores, dict):
            pub = as_float(subscores.get("publication_change"))
            views = as_float(subscores.get("view_change"))
            accel = as_float(subscores.get("acceleration"))
            add(positive, pub is not None and pub >= 60, "growing_publication_output")
            add(negative, pub is not None and pub < 40, "publication_activity_declining")
            add(positive, views is not None and views >= 60, "growing_views_per_day")
            add(negative, views is not None and views < 40, "views_per_day_declining")
            add(positive, accel is not None and accel >= 60, "broad_acceleration")
            add(negative, accel is not None and accel < 40, "deceleration_broad")

    competition = components.get("competition_level")
    competition_score = competition.score if competition else None
    if competition_score is not None and competition_score >= 60:
        add(positive, True, "comparatively_open_competition")
    if competition_score is not None and competition_score < 45:
        add(negative, True, "high_competition_pressure")
    if competition:
        details = competition.details
        top3_views = as_float(details.get("top3_views_share"))
        hhi_norm = as_float(details.get("hhi_views_normalized"))
        channels = as_int(details.get("channel_count")) or 0
        small_channels = as_int(details.get("small_channels_count")) or 0
        new_dynamics = details.get("new_participants_dynamics") or {}
        rate_change = (
            as_float(new_dynamics.get("publication_rate_change_ratio"))
            if isinstance(new_dynamics, dict)
            else None
        )
        add(positive, top3_views is not None and top3_views < 0.5, "views_not_overly_concentrated")
        add(negative, top3_views is not None and top3_views >= 0.6, "high_view_concentration_in_top3_channels")
        add(negative, hhi_norm is not None and hhi_norm >= 0.5, "high_channel_view_hhi")
        add(positive, channels >= 3 and (top3_views is None or top3_views < 0.75), "several_independent_authors")
        add(negative, rate_change is not None and rate_change > 0, "increasing_publication_frequency")
        add(positive, small_channels > 0, "small_channels_present")
        for limitation in details.get("limitations") or []:
            if str(limitation) == "channel_snapshots_missing_small_channel_count_not_substituted":
                add(unavailable, True, "channel_snapshots_missing_for_subscriber_metrics")
            elif str(limitation) in {
                "view_concentration_unavailable_no_period_view_history",
                "period_views_missing_for_some_videos",
            }:
                add(unavailable, True, str(limitation))

    newcomer = components.get("newcomer_success")
    newcomer_score = newcomer.score if newcomer else None
    if newcomer_score is not None and newcomer_score >= 60:
        add(positive, True, "successful_new_or_small_channels")
    if newcomer_score is not None and newcomer_score < 45:
        add(negative, True, "limited_newcomer_success")
    if newcomer:
        details = newcomer.details
        repeat = as_int(details.get("repeat_success_channels")) or 0
        add(positive, repeat >= 1, "repeatable_successful_newcomers")
        reason = newcomer.missing_reason or newcomer.basis
        if reason in {
            "no_verified_new_or_small_channels",
            "newcomer_performance_unavailable",
        } or newcomer.basis in {
            "no_verified_new_or_small_channels",
            "newcomer_performance_unavailable",
        }:
            # Missing ability to measure newcomer success is not failure.
            add(unavailable, True, f"newcomer_success_unavailable:{reason}")

    entry = components.get("entry_accessibility")
    entry_score = entry.score if entry else None
    if entry_score is not None and entry_score >= 60:
        add(positive, True, "accessible_observable_format")
    if entry_score is not None and entry_score < 45:
        add(negative, True, "low_entry_accessibility")
    if entry:
        details = entry.details
        successful_small = as_int(details.get("successful_small_or_new_channels")) or 0
        add(positive, successful_small > 0, "successful_small_authors_present")
        add(negative, True, "production_complexity_unknown")

    stability = components.get("market_stability")
    stability_score = stability.score if stability else None
    if stability_score is not None and stability_score >= 60:
        add(positive, True, "growth_sustained_across_windows")
    if stability_score is not None and stability_score < 45:
        add(negative, True, "weak_market_stability")
    if stability:
        details = stability.details
        fade_risk = as_float(details.get("fade_risk"))
        add(negative, fade_risk is not None and fade_risk >= 0.5, "fade_risk_signals")
        if details.get("emerging_without_history"):
            add(negative, True, "limited_historical_window_activity")

    if confidence >= config.moderate_confidence_threshold:
        add(positive, True, "sufficient_evidence_confidence")
    if confidence < config.moderate_confidence_threshold:
        add(negative, True, "low_or_moderate_evidence_confidence")
    if confidence < config.insufficient_confidence_threshold:
        add(negative, True, "insufficient_evidence_confidence")

    for name in missing_components:
        if name == "data_confidence":
            continue
        reason = missing_reasons.get(name, "not_available")
        # Absence of a component is reported separately, never as negative success.
        add(unavailable, True, f"missing_component:{name}:{reason}")

    if confidence_cap_applied:
        add(negative, True, "opportunity_score_capped_by_evidence_confidence")
    if coverage_cap_applied:
        add(unavailable, True, "opportunity_score_capped_by_component_coverage")
    if category == "insufficient_data":
        add(negative, True, "insufficient_data_for_reliable_score")
    elif score is not None and score < config.moderate_min_score:
        add(negative, True, "low_overall_opportunity_score")
    if potential_score is not None and not potential_score_is_confirmed:
        add(negative, True, "high_potential_not_confirmed_due_to_low_confidence")
    return positive, negative, unavailable


def compute_opportunity_score(
    components: dict[str, ComponentResult],
    *,
    config: OpportunityConfig,
    extra_limitations: list[str] | None = None,
) -> dict[str, object]:
    """Combine component results into Potential Score, Evidence Confidence and Opportunity Score.

    - Potential Score is the weighted average of available potential
      components (A-E) with their declared weights renormalized over what is
      available. It deliberately excludes Evidence Confidence.
    - Evidence Confidence is the data-confidence component on a 0-100 scale.
    - Opportunity Score is the blended weighted average (including the 15%
      Data Confidence component, weights renormalized only for absent optional
      components), limited by confidence caps and by a component-coverage cap
      so results with fewer available components cannot reach top categories;
      it becomes NULL when Evidence Confidence is below the configured minimum.
    """

    declared = config.weight_map()
    scores: dict[str, float | None] = {
        name: (
            float(components[name].score)
            if name in components and components[name].score is not None
            else None
        )
        for name in OPPORTUNITY_COMPONENTS
    }
    missing_components = [name for name in OPPORTUNITY_COMPONENTS if scores[name] is None]
    missing_reasons: dict[str, str] = {}
    for name in missing_components:
        component = components.get(name)
        missing_reasons[name] = (
            component.missing_reason if component and component.missing_reason else "not_available"
        )

    confidence_component = components.get("data_confidence")
    confidence_01 = 0.0
    if confidence_component is not None:
        confidence_01 = float(
            as_float(confidence_component.details.get("confidence_score")) or 0.0
        )
    evidence_confidence = round(confidence_01 * 100.0, 2)

    # Potential Score: only A-E, renormalized by declared potential weights.
    potential_declared_raw = {
        name: float(declared[name]) for name in POTENTIAL_COMPONENTS
    }
    potential_declared = normalized_weights(
        potential_declared_raw, set(POTENTIAL_COMPONENTS)
    )
    available_potential = [name for name in POTENTIAL_COMPONENTS if scores[name] is not None]
    potential_used = normalized_weights(potential_declared_raw, set(available_potential))
    potential_score: float | None = None
    if len(available_potential) >= config.min_available_potential_components and potential_used:
        potential_score = round(
            sum(float(scores[name]) * potential_used[name] for name in potential_used), 2  # type: ignore[arg-type]
        )

    # Blended raw score over all available components.
    available_all = {name for name in OPPORTUNITY_COMPONENTS if scores[name] is not None}
    weights_used = normalized_weights(declared, available_all)
    component_coverage = round(
        sum(declared[name] for name in available_all), 6
    )
    coverage_cap = (
        round(100.0 * min(1.0, max(0.0, component_coverage)), 2)
        if config.coverage_cap_enabled
        else 100.0
    )
    raw_blended: float | None = None
    if weights_used and len(available_potential) >= config.min_available_potential_components:
        raw_blended = sum(
            float(scores[name]) * weights_used[name] for name in weights_used  # type: ignore[arg-type]
        )

    missing_required = [
        name for name in config.required_components if scores.get(name) is None
    ]
    insufficient_reasons: list[str] = []
    if missing_required:
        insufficient_reasons.append(
            "missing_required_components:" + ",".join(missing_required)
        )
    if len(available_potential) < config.min_available_potential_components:
        insufficient_reasons.append("insufficient_available_potential_components")
    if confidence_01 < config.insufficient_confidence_threshold:
        insufficient_reasons.append("low_evidence_confidence")

    raw_score_rounded = round(raw_blended, 2) if raw_blended is not None else None
    confidence_cap: float | None = None
    confidence_caps: list[dict[str, object]] = []
    confidence_cap_applied = False
    coverage_cap_applied = False
    opportunity_score: float | None = None
    if raw_blended is not None:
        if confidence_01 < config.low_confidence_threshold:
            confidence_cap = config.low_confidence_score_cap
            confidence_caps.append(
                {
                    "reason": "low_evidence_confidence_cap",
                    "threshold": config.low_confidence_threshold,
                    "cap": config.low_confidence_score_cap,
                }
            )
        elif confidence_01 < config.moderate_confidence_threshold:
            confidence_cap = config.moderate_confidence_score_cap
            confidence_caps.append(
                {
                    "reason": "moderate_evidence_confidence_cap",
                    "threshold": config.moderate_confidence_threshold,
                    "cap": config.moderate_confidence_score_cap,
                }
            )
        if insufficient_reasons:
            opportunity_score = None
        else:
            uncapped = raw_score_rounded if raw_score_rounded is not None else raw_blended
            effective_confidence_cap = (
                confidence_cap if confidence_cap is not None else 100.0
            )
            effective_cap = min(effective_confidence_cap, coverage_cap)
            opportunity_score = round(min(float(uncapped), effective_cap), 2)
            confidence_cap_applied = (
                confidence_cap is not None and float(uncapped) > confidence_cap
            )
            coverage_cap_applied = (
                config.coverage_cap_enabled
                and component_coverage < 1.0 - 1e-9
                and float(uncapped) > coverage_cap
            )

    category = classify_opportunity(
        opportunity_score,
        confidence_01,
        config,
        component_coverage=component_coverage,
    )
    potential_score_is_confirmed = (
        potential_score is not None and opportunity_score is not None
    )
    potential_score_status = (
        "confirmed_by_evidence"
        if potential_score_is_confirmed
        else (
            "indicative_only_insufficient_evidence"
            if potential_score is not None
            else "not_available"
        )
    )

    component_explanations: dict[str, object] = {}
    weighted_terms: dict[str, float] = {}
    if opportunity_score is not None or raw_blended is not None:
        for name in weights_used:
            weighted_terms[name] = float(scores[name]) * weights_used[name]  # type: ignore[arg-type]
    for name in OPPORTUNITY_COMPONENTS:
        component = components.get(name)
        score = scores[name]
        weight_used = weights_used.get(name, 0.0)
        explanation: dict[str, object] = {
            "score": r(score, 2),
            "weight_declared": r(declared[name], 6),
            "weight_used": r(weight_used, 6),
            "weighted_points": (
                r(weighted_terms[name], 4) if name in weighted_terms else None
            ),
            "basis": component.basis if component is not None else "not_available",
            "missing_reason": missing_reasons.get(name),
        }
        if component is not None:
            explanation["raw"] = component.details
        component_explanations[name] = explanation

    potential_terms: dict[str, float] = {}
    if potential_score is not None:
        for name in potential_used:
            potential_terms[name] = float(scores[name]) * potential_used[name]  # type: ignore[arg-type]

    if opportunity_score is None:
        summary = (
            "Opportunity Score not calculated: "
            + ", ".join(insufficient_reasons or ["insufficient_data"])
        )
        if potential_score is not None:
            summary += (
                f"; Potential Score {potential_score:.2f}/100 is unconfirmed and "
                "shown for diagnostics only"
            )
    else:
        summary = (
            f"Opportunity Score {opportunity_score:.2f}/100 ({category}); "
            f"Potential Score {potential_score:.2f}/100; "
            f"Evidence Confidence {evidence_confidence:.2f}/100"
        )

    limitations = _collect_limitations(
        components,
        missing_components,
        missing_reasons,
        confidence_caps,
        list(extra_limitations or []),
        coverage_cap_applied=coverage_cap_applied,
        component_coverage=component_coverage,
    )
    positive_signals, negative_signals, unavailable_signals = _build_signals(
        components,
        score=opportunity_score,
        potential_score=potential_score,
        potential_score_is_confirmed=potential_score_is_confirmed,
        confidence=confidence_01,
        category=category,
        confidence_cap_applied=confidence_cap_applied,
        coverage_cap_applied=coverage_cap_applied,
        missing_components=missing_components,
        missing_reasons=missing_reasons,
        config=config,
    )

    explanation: dict[str, object] = {
        "summary": summary,
        "method": (
            "Potential Score = declared-weight average of available A-E components "
            "renormalized; Evidence Confidence = 0-100 data-quality score; "
            "Opportunity Score = blended declared weights (including 15% Data "
            "Confidence, renormalized for absent optional components), capped by "
            "Evidence Confidence and by component weight coverage; NULL below minimum "
            "confidence or when required components are missing. Missing data is never "
            "replaced with zero and is not treated as measured failure."
        ),
        "algorithm_version": OPPORTUNITY_ALGORITHM_VERSION,
        "opportunity_score": opportunity_score,
        "potential_score": potential_score,
        "potential_score_is_confirmed": potential_score_is_confirmed,
        "potential_score_status": potential_score_status,
        "evidence_confidence": evidence_confidence,
        "category": category,
        "components": component_explanations,
        "weights_declared": {name: r(value, 6) for name, value in declared.items()},
        "weights_used": {name: r(value, 6) for name, value in weights_used.items()},
        "potential_weights_declared": {
            name: r(value, 6) for name, value in potential_declared.items()
        },
        "potential_weights_used": {
            name: r(value, 6) for name, value in potential_used.items()
        },
        "potential_weighted_points": {
            name: r(value, 4) for name, value in potential_terms.items()
        },
        "missing_components": missing_components,
        "missing_reasons": missing_reasons,
        "unweighted_available_components": sorted(available_all),
        "component_weight_coverage": r(component_coverage, 6),
        "coverage_cap": r(coverage_cap, 2),
        "coverage_cap_applied": coverage_cap_applied,
        "raw_blended_score": raw_score_rounded,
        "confidence_cap": confidence_cap,
        "confidence_cap_applied": confidence_cap_applied,
        "confidence_caps": confidence_caps,
        "insufficient_reasons": list(dict.fromkeys(insufficient_reasons)),
        "confidence": {
            "score": r(confidence_01, 4),
            "score_0_100": evidence_confidence,
            "components": (
                confidence_component.details.get("components")
                if confidence_component is not None
                else None
            ),
            "caps": (
                confidence_component.details.get("caps")
                if confidence_component is not None
                else []
            ),
            "reasons": (
                confidence_component.details.get("reasons")
                if confidence_component is not None
                else []
            ),
        },
        "positive_signals": positive_signals,
        "negative_signals": negative_signals,
        "unavailable_signals": unavailable_signals,
        "limitations": limitations,
        "thresholds": {
            "exceptional_min_score": config.exceptional_min_score,
            "high_min_score": config.high_min_score,
            "moderate_min_score": config.moderate_min_score,
            "exceptional_min_confidence": config.exceptional_min_confidence,
            "high_min_confidence": config.high_min_confidence,
            "moderate_min_confidence": config.moderate_min_confidence,
            "insufficient_confidence_threshold": config.insufficient_confidence_threshold,
            "low_confidence_threshold": config.low_confidence_threshold,
            "low_confidence_score_cap": config.low_confidence_score_cap,
            "moderate_confidence_threshold": config.moderate_confidence_threshold,
            "moderate_confidence_score_cap": config.moderate_confidence_score_cap,
            "coverage_cap_enabled": config.coverage_cap_enabled,
            "exceptional_requires_full_coverage": config.exceptional_requires_full_coverage,
        },
    }

    return {
        "opportunity_score": opportunity_score,
        "potential_score": potential_score,
        "potential_score_is_confirmed": potential_score_is_confirmed,
        "potential_score_status": potential_score_status,
        "evidence_confidence": evidence_confidence,
        "confidence_score": round(confidence_01, 4),
        "category": category,
        "component_coverage": component_coverage,
        "component_weight_coverage": component_coverage,
        "coverage_cap": coverage_cap,
        "coverage_cap_applied": coverage_cap_applied,
        "component_scores": {name: r(value, 2) for name, value in scores.items()},
        "weights": {
            "declared": {name: r(value, 6) for name, value in declared.items()},
            "used": {name: r(value, 6) for name, value in weights_used.items()},
            "potential_declared": {
                name: r(value, 6) for name, value in potential_declared.items()
            },
            "potential_used": {
                name: r(value, 6) for name, value in potential_used.items()
            },
        },
        "explanation": explanation,
        "limitations": limitations,
        "positive_signals": positive_signals,
        "negative_signals": negative_signals,
        "unavailable_signals": unavailable_signals,
        "missing_components": missing_components,
        "missing_reasons": missing_reasons,
    }
