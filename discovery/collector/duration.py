from __future__ import annotations

import re

from discovery.database.records import VIDEO_FORMATS

_DURATION_RE = re.compile(
    r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$"
)

FORMAT_SHORT_CANDIDATE = VIDEO_FORMATS[0]
FORMAT_LONG_FORM = VIDEO_FORMATS[1]
FORMAT_UNKNOWN = VIDEO_FORMATS[2]


def parse_duration_seconds(value: object) -> int | None:
    """Parse an ISO 8601 duration as returned by YouTube (for example PT1H2M3S).

    Returns None for missing, malformed or unsupported (fractional) values; the
    original ISO string is kept separately by the collector.
    """

    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _DURATION_RE.fullmatch(text)
    if match is None:
        return None
    weeks, days, hours, minutes, seconds = match.groups()
    if not any(component is not None for component in match.groups()):
        return None
    if "T" in text and not any(component is not None for component in (hours, minutes, seconds)):
        return None
    total = (
        int(weeks or 0) * 604800
        + int(days or 0) * 86400
        + int(hours or 0) * 3600
        + int(minutes or 0) * 60
        + int(seconds or 0)
    )
    return total


def classify_format(duration_seconds: int | None, short_max_seconds: int) -> tuple[str, bool]:
    """Classify a video using duration as a heuristic only.

    The YouTube Data API does not expose a reliable Shorts flag. Every non-unknown
    result therefore carries estimate=True. Missing duration is 'unknown', never
    silently treated as long-form.
    """

    if isinstance(short_max_seconds, bool) or not isinstance(short_max_seconds, int) or short_max_seconds < 1:
        raise ValueError("short_max_seconds must be a positive integer")
    if duration_seconds is None:
        return FORMAT_UNKNOWN, True
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int):
        raise TypeError("duration_seconds must be an int or None")
    if duration_seconds < 0:
        raise ValueError("duration_seconds must not be negative")
    if duration_seconds <= short_max_seconds:
        return FORMAT_SHORT_CANDIDATE, True
    return FORMAT_LONG_FORM, True
