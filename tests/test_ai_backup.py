from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from discovery.ai.backup import (
    STAGE6_TABLES,
    create_stage6_backup,
    verify_stage6_backup,
)
from discovery.database import Database
from discovery.database.migrations import upgrade_database
from tests.conftest import sqlite_url

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def test_stage6_backup_is_verified_and_does_not_overwrite_by_default(tmp_path, repository, clock):
    clock.set(AS_OF)
    destination = tmp_path / "nested" / "stage6_backup.sqlite"
    backup = create_stage6_backup(repository.db, destination, clock=clock)
    assert destination.exists()
    assert backup["path"] == str(destination.resolve())
    assert backup["integrity_check"] == "ok"
    assert backup["schema_version"] == "0012"
    assert set(backup["table_counts"]) == set(STAGE6_TABLES)
    assert backup["created_at"] == AS_OF.isoformat()

    verified = verify_stage6_backup(destination)
    assert verified["integrity_check"] == "ok"
    assert verified["table_counts"] == backup["table_counts"]

    with pytest.raises(FileExistsError):
        create_stage6_backup(repository.db, destination, clock=clock)
    overwritten = create_stage6_backup(
        repository.db, destination, overwrite=True, clock=clock
    )
    assert overwritten["integrity_check"] == "ok"

    # Backups from existing Stage 1-5 data are also complete SQLite snapshots.
    conn = sqlite3.connect(destination)
    try:
        assert conn.execute("SELECT COUNT(*) FROM search_queries").fetchone()[0] == 12
        assert conn.execute("SELECT COUNT(*) FROM ai_runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_stage6_backup_rejects_same_path_and_memory_database(tmp_path, database):
    path = tmp_path / "same.sqlite"
    upgrade_database(sqlite_url(path))
    db = Database(sqlite_url(path))
    try:
        with pytest.raises(ValueError):
            create_stage6_backup(db, path)
    finally:
        db.dispose()

    memory_db = Database("sqlite:///:memory:")
    try:
        with pytest.raises(ValueError):
            create_stage6_backup(memory_db, tmp_path / "mem.sqlite")
    finally:
        memory_db.dispose()


def test_stage6_backup_verification_rejects_corrupt_or_incomplete_files(tmp_path):
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_text("not a sqlite database", encoding="utf-8")
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        verify_stage6_backup(corrupt)

    path = tmp_path / "no_ai_tables.sqlite"
    upgrade_database(sqlite_url(path), "0008")
    with pytest.raises(ValueError, match="missing Stage 6 tables"):
        verify_stage6_backup(path)

    with pytest.raises(FileNotFoundError):
        verify_stage6_backup(tmp_path / "missing.sqlite")
    with pytest.raises(ValueError, match="file-based"):
        create_stage6_backup(":memory:", tmp_path / "x.sqlite")
    with pytest.raises(FileNotFoundError):
        create_stage6_backup(tmp_path / "missing_source.sqlite", tmp_path / "x.sqlite")
