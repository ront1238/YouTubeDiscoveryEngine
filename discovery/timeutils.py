from __future__ import annotations

from datetime import datetime, timezone

UTC = timezone.utc


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(UTC)


def to_utc(value: datetime | str) -> datetime:
    """Convert a datetime or ISO-8601 string to timezone-aware UTC.

    Naive datetimes and strings without an offset are interpreted as UTC.
    Invalid values raise ValueError/TypeError instead of being silently replaced.
    """

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("Empty datetime string")
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        parsed = datetime.fromisoformat(text)
    else:
        raise TypeError(f"Unsupported datetime value: {type(value).__name__}")

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_utc(value: object) -> datetime | None:
    """Best-effort conversion for optional external values; invalid input becomes None."""

    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if not isinstance(value, (datetime, str)):
        return None
    try:
        return to_utc(value)
    except (TypeError, ValueError):
        return None
