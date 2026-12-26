from __future__ import annotations

SORT_FIELDS = {
    "velocity": "velocity_per_hour",
    "acceleration": "acceleration_per_hour2",
    "outlier": "outlier_score",
}
FORMAT_FILTERS = ("all", "short_candidate", "long_form", "unknown")


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")


def _metric_field(sort_by: str) -> str:
    if sort_by in SORT_FIELDS:
        return SORT_FIELDS[sort_by]
    if sort_by == "confidence":
        return "data_confidence"
    raise ValueError(
        "sort_by must be one of: " + ", ".join((*SORT_FIELDS, "confidence"))
    )


def language_matches(row: dict[str, object], language: str | None) -> bool:
    if language is None:
        return True
    wanted = language.strip().lower()
    if not wanted or wanted == "all":
        return True
    for field in ("default_language", "default_audio_language"):
        value = row.get(field)
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized == wanted or normalized.startswith(wanted + "-"):
                return True
    return False


def filter_rows(
    rows: list[dict[str, object]],
    *,
    format_filter: str = "all",
    language: str | None = None,
    min_confidence: float | None = None,
) -> list[dict[str, object]]:
    if format_filter not in FORMAT_FILTERS:
        raise ValueError("format_filter must be one of: " + ", ".join(FORMAT_FILTERS))
    if min_confidence is not None and not 0.0 <= float(min_confidence) <= 1.0:
        raise ValueError("min_confidence must be between 0 and 1")

    selected: list[dict[str, object]] = []
    for row in rows:
        if format_filter != "all" and row.get("format") != format_filter:
            continue
        if not language_matches(row, language):
            continue
        if min_confidence is not None:
            confidence = row.get("data_confidence")
            if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
                continue
            if float(confidence) < float(min_confidence):
                continue
        selected.append(row)
    return selected


def sort_rows(
    rows: list[dict[str, object]],
    *,
    sort_by: str = "velocity",
    descending: bool = True,
) -> list[dict[str, object]]:
    """Sort by metric or confidence; NULL values always go last."""

    field = _metric_field(sort_by)

    def value(row: dict[str, object]) -> float:
        raw = row.get(field)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return 0.0

    ordered = sorted(rows, key=lambda row: str(row.get("video_id") or ""))
    if descending:
        ordered.sort(key=lambda row: (row.get(field) is not None, value(row)), reverse=True)
    else:
        # Ascending: present values ascending, NULLs still last.
        ordered.sort(
            key=lambda row: (
                row.get(field) is None,
                value(row),
            )
        )
    return ordered


def select_ranked(
    rows: list[dict[str, object]],
    *,
    format_filter: str = "all",
    language: str | None = None,
    min_confidence: float | None = None,
    sort_by: str = "velocity",
    limit: int = 20,
) -> list[dict[str, object]]:
    _validate_limit(limit)
    filtered = filter_rows(
        rows,
        format_filter=format_filter,
        language=language,
        min_confidence=min_confidence,
    )
    return sort_rows(filtered, sort_by=sort_by)[:limit]


def select_section(
    rows: list[dict[str, object]],
    *,
    flag: str,
    sort_by: str,
    format_filter: str = "all",
    language: str | None = None,
    limit: int = 20,
    ascending: bool = False,
) -> list[dict[str, object]]:
    """Select rows with a truthy viral flag for a report section."""

    _validate_limit(limit)
    filtered = [
        row
        for row in filter_rows(rows, format_filter=format_filter, language=language)
        if row.get(flag) is True
    ]
    return sort_rows(filtered, sort_by=sort_by, descending=not ascending)[:limit]
