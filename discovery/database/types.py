from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from discovery.timeutils import to_utc


class UTCDateTime(TypeDecorator[datetime]):
    """Store timestamps as UTC and always return timezone-aware UTC datetimes.

    SQLite has no native timezone support, so values are stored as naive UTC
    datetimes and re-tagged as UTC when read back. Aware datetimes are converted
    to UTC before binding; naive datetimes are interpreted as UTC.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | str | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        normalized = to_utc(value)
        if dialect.name == "sqlite":
            return normalized.replace(tzinfo=None)
        return normalized

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return to_utc(value)
