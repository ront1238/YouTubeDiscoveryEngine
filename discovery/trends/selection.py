from __future__ import annotations

from discovery.trends.config import TREND_STATUSES

TREND_SORT_FIELDS = {
    "score": "trend_score",
    "content_growth": "content_growth_score",
    "view_growth": "view_growth_score",
    "channel_spread": "channel_spread_score",
    "outlier_density": "outlier_density_score",
    "recency": "recency_score",
    "confidence": "data_confidence_score",
}
FORMAT_FILTERS = ("all", "short_candidate", "long_form", "unknown")


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")


def _matches_language(distribution: object, language: str | None) -> bool:
    if language is None:
        return True
    wanted = language.strip().lower()
    if not wanted or wanted == "all":
        return True
    if not isinstance(distribution, dict):
        return False
    for key, count in distribution.items():
        if not isinstance(key, str) or not count:
            continue
        normalized = key.strip().lower()
        if normalized == wanted or normalized.startswith(wanted + "-"):
            return True
    return False


def _matches_format(distribution: object, format_filter: str) -> bool:
    if format_filter == "all":
        return True
    if format_filter not in FORMAT_FILTERS:
        raise ValueError("format_filter must be one of: " + ", ".join(FORMAT_FILTERS))
    return isinstance(distribution, dict) and int(distribution.get(format_filter, 0) or 0) > 0


def select_trends(
    rows: list[dict[str, object]],
    *,
    status: str | None = None,
    language: str | None = None,
    format_filter: str = "all",
    sort_by: str = "score",
    limit: int = 20,
) -> list[dict[str, object]]:
    """Filter and sort persisted trend rows; NULL scores always go last."""

    _validate_limit(limit)
    if status is not None and status not in TREND_STATUSES:
        raise ValueError("status must be one of: " + ", ".join(TREND_STATUSES))
    if sort_by not in TREND_SORT_FIELDS:
        raise ValueError("sort_by must be one of: " + ", ".join(TREND_SORT_FIELDS))
    if format_filter not in FORMAT_FILTERS:
        raise ValueError("format_filter must be one of: " + ", ".join(FORMAT_FILTERS))

    selected = []
    for row in rows:
        if status is not None and row.get("status") != status:
            continue
        if not _matches_language(row.get("language_distribution"), language):
            continue
        if not _matches_format(row.get("format_distribution"), format_filter):
            continue
        selected.append(row)

    field = TREND_SORT_FIELDS[sort_by]

    def metric(row: dict[str, object]) -> float:
        raw = row.get(field)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return 0.0

    selected.sort(key=lambda row: str(row.get("trend_key") or ""))
    selected.sort(key=lambda row: (row.get(field) is not None, metric(row)), reverse=True)
    return selected[:limit]
