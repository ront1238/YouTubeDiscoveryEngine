from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import time

from sqlalchemy import URL, create_engine, event, make_url
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


def _configure_sqlite_connection(dbapi_connection: object, is_file_database: bool) -> None:
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    try:
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        if is_file_database:
            # journal_mode=WAL persists in the database header. Checking the
            # current mode before switching avoids 'database is locked' races
            # when several connections/processes open the same file at once.
            row = cursor.execute("PRAGMA journal_mode").fetchone()
            current_mode = str(row[0]).lower() if row and row[0] is not None else ""
            if current_mode != "wal":
                for attempt in range(20):
                    try:
                        cursor.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError:
                        if attempt == 19:
                            raise
                        time.sleep(0.05)
    finally:
        cursor.close()


def create_sqlite_engine(database_url: URL | str, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy engine for a local SQLite database.

    The parent directory is created if needed. Every pooled connection gets
    foreign-key enforcement, a busy timeout and (for file databases) WAL mode.
    """

    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        raise ValueError("Only SQLite databases are supported at this stage")

    database = url.database
    is_file_database = bool(database) and database != ":memory:"
    if is_file_database:
        Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)

    engine_kwargs: dict[str, object] = {"echo": echo, "future": True}
    if not is_file_database:
        engine_kwargs["poolclass"] = StaticPool
        engine_kwargs["connect_args"] = {"check_same_thread": False}

    engine = create_engine(url, **engine_kwargs)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: object, _connection_record: object) -> None:
        _configure_sqlite_connection(dbapi_connection, is_file_database)

    return engine


class Database:
    """Owns the SQLAlchemy engine and session factory.

    Use ``with Database(...) as db`` or call ``dispose()`` explicitly. Each
    ``with db.session() as session`` block commits on success, rolls back on
    error and always closes the session.
    """

    def __init__(self, database_url: URL | str, *, echo: bool = False) -> None:
        self.url = make_url(database_url)
        if self.url.get_backend_name() != "sqlite":
            raise ValueError("Only SQLite databases are supported at this stage")
        self.engine = create_sqlite_engine(self.url, echo=echo)
        self.session_factory: sessionmaker[Session] = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
            class_=Session,
        )

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self.session_factory()
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    def dispose(self) -> None:
        self.engine.dispose()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.dispose()
