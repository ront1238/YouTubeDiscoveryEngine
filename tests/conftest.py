from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.engine import URL

from discovery.database import Database, Repository
from discovery.database.migrations import upgrade_database

UTC = timezone.utc


def sqlite_url(path) -> URL:
    return URL.create("sqlite", database=str(path))


class MutableClock:
    def __init__(self, initial: datetime | None = None) -> None:
        self.current = initial or datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current

    def set(self, value: datetime) -> datetime:
        self.current = value
        return value


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock()


@pytest.fixture
def database(tmp_path):
    url = sqlite_url(tmp_path / "test.db")
    upgrade_database(url)
    db = Database(url)
    try:
        yield db
    finally:
        db.dispose()


@pytest.fixture
def repository(database, clock) -> Repository:
    return Repository(
        database,
        snapshot_dedup_interval=timedelta(minutes=15),
        clock=clock,
    )
