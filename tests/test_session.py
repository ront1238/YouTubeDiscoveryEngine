from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import event, select, text

from discovery.database import CollectionRun, Database
from tests.conftest import sqlite_url

UTC = timezone.utc


def test_session_is_committed_and_connection_is_returned_to_pool(database):
    pool = database.engine.pool
    assert pool.checkedout() == 0

    with database.session() as session:
        session.add(CollectionRun(command="test", started_at=datetime(2026, 1, 1, tzinfo=UTC)))
        session.flush()
        assert pool.checkedout() == 1

    assert pool.checkedout() == 0
    with database.session() as session:
        runs = session.scalars(select(CollectionRun)).all()
        assert [run.command for run in runs] == ["test"]
    assert pool.checkedout() == 0


def test_session_rolls_back_and_closes_on_error(database):
    pool = database.engine.pool
    with pytest.raises(RuntimeError, match="boom"):
        with database.session() as session:
            session.add(
                CollectionRun(command="rollback-me", started_at=datetime(2026, 1, 1, tzinfo=UTC))
            )
            session.flush()
            assert pool.checkedout() == 1
            raise RuntimeError("boom")

    assert pool.checkedout() == 0
    with database.session() as session:
        assert session.scalars(select(CollectionRun)).all() == []


def test_session_closes_on_keyboard_interrupt(database):
    pool = database.engine.pool
    with pytest.raises(KeyboardInterrupt):
        with database.session() as session:
            session.execute(text("SELECT 1"))
            raise KeyboardInterrupt
    assert pool.checkedout() == 0


def test_database_context_manager_disposes_engine(tmp_path):
    url = sqlite_url(tmp_path / "dispose.db")
    closed_connections: list[object] = []
    with Database(url) as db:
        event.listen(db.engine, "close", lambda _conn, _rec: closed_connections.append(_rec))
        with db.session() as session:
            session.execute(text("SELECT 1"))
        assert db.engine.pool.checkedout() == 0
        assert db.engine.pool.checkedin() == 1
        assert closed_connections == []
    assert db.engine.pool.checkedin() == 0
    assert len(closed_connections) == 1


def test_database_rejects_non_sqlite_urls():
    with pytest.raises(ValueError):
        Database("postgresql://user:pass@localhost/db")
