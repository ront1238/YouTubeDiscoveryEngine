from __future__ import annotations

from discovery.opportunities.config import OPPORTUNITY_CATEGORIES

OPPORTUNITY_SORT_FIELDS = {
    "score": "opportunity_score",
    "opportunity_score": "opportunity_score",
    "potential": "potential_score",
    "potential_score": "potential_score",
    "confidence": "evidence_confidence",
    "evidence_confidence": "evidence_confidence",
    "trend_momentum": "trend_momentum",
    "competition_level": "competition_level",
    "newcomer_success": "newcomer_success",
    "entry_accessibility": "entry_accessibility",
    "market_stability": "market_stability",
    "data_confidence": "data_confidence",
}

COMPONENT_SORT_FIELDS = frozenset(
    {
        "trend_momentum",
        "competition_level",
        "newcomer_success",
        "entry_accessibility",
        "market_stability",
        "data_confidence",
    }
)


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")


def select_opportunities(
    rows: list[dict[str, object]],
    *,
    category: str | None = None,
    sort_by: str = "score",
    limit: int = 20,
) -> list[dict[str, object]]:
    """Filter by category and sort by Opportunity Score or a component.

    NULL values always go last; ties are ordered by trend_key for determinism.
    """

    _validate_limit(limit)
    if category is not None and category not in OPPORTUNITY_CATEGORIES:
        raise ValueError(
            "category must be one of: " + ", ".join(OPPORTUNITY_CATEGORIES)
        )
    if sort_by not in OPPORTUNITY_SORT_FIELDS:
        raise ValueError(
            "sort_by must be one of: " + ", ".join(OPPORTUNITY_SORT_FIELDS)
        )
    field = OPPORTUNITY_SORT_FIELDS[sort_by]

    selected = [
        row for row in rows if category is None or row.get("category") == category
    ]

    def metric(row: dict[str, object]) -> float:
        if field in COMPONENT_SORT_FIELDS:
            components = row.get("components")
            raw = components.get(field) if isinstance(components, dict) else None
        else:
            raw = row.get(field)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return 0.0

    def present(row: dict[str, object]) -> bool:
        if field in COMPONENT_SORT_FIELDS:
            components = row.get("components")
            raw = components.get(field) if isinstance(components, dict) else None
        else:
            raw = row.get(field)
        return isinstance(raw, (int, float)) and not isinstance(raw, bool)

    selected.sort(key=lambda row: str(row.get("trend_key") or ""))
    selected.sort(key=lambda row: (present(row), metric(row)), reverse=True)
    return selected[:limit]
