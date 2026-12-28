"""Analytical hypothesis card structure for future Stage 8.5 delivery.

This module builds plain Python dictionaries; it never sends Telegram or any
other external message. Confidence fields are evidence quality metrics, not a
probability of future video success.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence


def build_analytical_card(
    hypothesis: Mapping[str, object],
    *,
    observations: Sequence[Mapping[str, object]] = (),
    counterexamples: Sequence[Mapping[str, object]] = (),
    validations: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Return the canonical analytical card for one hypothesis version."""

    association = hypothesis.get("association")
    if not isinstance(association, Mapping):
        association = {}
    observed_feature_names = [
        str(item.get("feature_name"))
        for item in observations
        if item.get("split") == "discovery"
    ]
    alternative_explanations = [
        {
            "category": item.get("category"),
            "reason": item.get("reason"),
            "channel_id": item.get("channel_id"),
            "metrics": item.get("metrics"),
        }
        for item in counterexamples
        if item.get("category") in {
            "dominant_channel",
            "topic_dependence",
            "period_dependence",
            "alternative_explanation",
        }
    ]
    counterexample_videos = [
        {
            "category": item.get("category"),
            "video_id": item.get("video_id"),
            "channel_id": item.get("channel_id"),
            "reason": item.get("reason"),
        }
        for item in counterexamples
        if item.get("category")
        in {"control_with_feature", "success_without_feature"}
    ]
    evidence_level = {
        "data_confidence": hypothesis.get("data_confidence"),
        "evidence_confidence": hypothesis.get("evidence_confidence"),
        "association_strength": hypothesis.get("association_strength"),
        "replication_confidence": hypothesis.get("replication_confidence"),
        "validation_status": hypothesis.get("validation_status"),
        # Explicitly NOT a probability of future success:
        "interpretation": "evidence quality only, not a probability of future success",
    }
    last_updated = hypothesis.get("created_at")
    if hasattr(last_updated, "isoformat"):
        last_updated = last_updated.isoformat()
    return {
        "hypothesis_id": hypothesis.get("id"),
        "hypothesis_key": hypothesis.get("hypothesis_key"),
        "version": hypothesis.get("version"),
        "title": hypothesis.get("name"),
        "mechanic_type": hypothesis.get("mechanic_type"),
        "summary": hypothesis.get("description"),
        "observed_features": observed_feature_names,
        "observed_facts": hypothesis.get("observed_facts"),
        "association": dict(association),
        "video_count": int(hypothesis.get("supporting_videos") or 0),
        "independent_channel_count": int(
            hypothesis.get("supporting_channels") or 0
        ),
        "sample_videos": int(hypothesis.get("sample_videos") or 0),
        "sample_channels": int(hypothesis.get("sample_channels") or 0),
        "control_videos": int(hypothesis.get("control_videos") or 0),
        "control_channels": int(hypothesis.get("control_channels") or 0),
        "evidence_level": evidence_level,
        "counterexamples": counterexample_videos,
        "alternative_explanations": alternative_explanations,
        "validation_status": hypothesis.get("validation_status"),
        "hypothesis_status": hypothesis.get("status"),
        "early_signal": bool(hypothesis.get("early_signal")),
        "early_signal_reasons": hypothesis.get("early_signal_reasons") or [],
        "validations": [
            {
                "method": item.get("method"),
                "split": item.get("split"),
                "passed": item.get("passed"),
                "statistic_name": item.get("statistic_name"),
                "statistic_value": item.get("statistic_value"),
                "p_value": item.get("p_value"),
                "adjusted_p_value": item.get("adjusted_p_value"),
            }
            for item in validations
        ],
        "limitations": hypothesis.get("limitations") or [],
        "last_updated_at": last_updated,
        "disclaimer": (
            "Наблюдаемая статистическая ассоциация на исторической выборке; "
            "не является причинно-следственной связью, прогнозом виральности "
            "или вероятностью успеха будущего видео."
        ),
    }


def format_card_text(card: Mapping[str, object]) -> str:
    """Human-readable variant of the card (still no delivery side effects)."""

    lines = [
        f"Механика: {card.get('title')}",
        f"Кратко: {card.get('summary') or 'н/д'}",
        f"Наблюдаемые признаки: {', '.join(card.get('observed_features') or []) or 'н/д'}",
        f"Видео (поддержка): {card.get('video_count')}",
        f"Независимые каналы: {card.get('independent_channel_count')}",
        f"Статус проверки: {card.get('validation_status')} ({card.get('hypothesis_status')})",
    ]
    level = card.get("evidence_level") or {}
    lines.append(
        "Доказательность: "
        f"data={level.get('data_confidence')}, "
        f"evidence={level.get('evidence_confidence')}, "
        f"association={level.get('association_strength')}, "
        f"replication={level.get('replication_confidence')}"
    )
    lines.append(f"Последнее обновление: {card.get('last_updated_at')}")
    counterexamples = card.get("counterexamples") or []
    lines.append(f"Контрпримеры: {len(counterexamples)}")
    for item in counterexamples[:5]:
        lines.append(
            f"  - {item.get('category')}: video={item.get('video_id')} — {item.get('reason')}"
        )
    alternatives = card.get("alternative_explanations") or []
    if alternatives:
        lines.append("Альтернативные объяснения:")
        for item in alternatives:
            lines.append(f"  - {item.get('reason')}")
    lines.append(str(card.get("disclaimer")))
    return "\n".join(lines)


__all__ = ["build_analytical_card", "format_card_text"]
