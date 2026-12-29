from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.schema import ForeignKeyConstraint, Table

from discovery.database import models as _models  # noqa: F401  (register metadata)
from discovery.database.base import Base
from discovery.database.session import Database
from discovery.timeutils import to_utc, utc_now

STAGE6_TABLES: tuple[str, ...] = (
    "ai_runs",
    "ai_analyses",
    "ai_concepts",
    "ai_analysis_concepts",
    "ai_llm_calls",
)
STAGE7_TABLES: tuple[str, ...] = (
    "monitor_state",
    "monitor_cycles",
    "monitor_alerts",
    "monitor_alert_state",
    "telegram_updates",
)
STAGE81_TABLES: tuple[str, ...] = (
    "thumbnail_assets",
    "video_thumbnail_observations",
    "video_feature_records",
    "analysis_jobs",
)
STAGE82_TABLES: tuple[str, ...] = (
    "stage8_budget_reservations",
    "stage8_budget_events",
)
STAGE83_TABLES: tuple[str, ...] = (
    "pattern_runs",
    "pattern_hypotheses",
    "pattern_observations",
    "pattern_evidence",
    "pattern_counterexamples",
    "pattern_validations",
    "pattern_snapshots",
)
STAGE815_TABLES: tuple[str, ...] = (
    "channel_visual_metadata",
    "channel_image_observations",
    "channel_feature_records",
    "video_transcripts",
)
STAGE8_TABLES: tuple[str, ...] = (
    STAGE81_TABLES + STAGE82_TABLES + STAGE83_TABLES + STAGE815_TABLES
)
_STAGE8_METADATA_COLUMNS = ("description", "topic_categories")
_STAGE815_COLUMNS: dict[str, tuple[str, ...]] = {
    "monitor_state": ("last_common_denominator_digest",),
    "pattern_hypotheses": (
        "niche_count",
        "language_count",
        "is_cross_niche",
        "evidence_tier",
    ),
}
STAGE8_SCHEMA_VERSION = "0015"
STAGE6_SCHEMA_VERSIONS = frozenset(
    {"0009", "0010", "0011", "0012", "0013", "0014", "0015"}
)

_CHECK_NAME_RE = re.compile(
    r"CONSTRAINT\s+[\"`\[]?(?P<name>[A-Za-z0-9_]+)[\"`\]]?\s+CHECK\b",
    re.IGNORECASE,
)


def _sqlite_path_from_database(database: Database | str | Path) -> Path:
    if isinstance(database, Database):
        raw = database.url.database
    else:
        raw = str(database)
    if not raw or raw == ":memory:":
        raise ValueError("Stage 6 backup requires a file-based SQLite database")
    path = Path(raw).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"SQLite database does not exist: {path}")
    return path


def _normalize_type(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _expected_table_schema(table: Table) -> dict[str, object]:
    dialect = sqlite_dialect.dialect()
    columns = {
        column.name: (
            _normalize_type(column.type.compile(dialect=dialect)),
            bool(column.nullable),
            bool(column.primary_key),
        )
        for column in table.columns
    }
    indexes = {
        index.name: (
            tuple(column.name for column in index.columns),
            bool(index.unique),
        )
        for index in table.indexes
        if index.name
    }
    unique_columns: set[tuple[str, ...]] = set()
    unique_names: set[str] = set()
    foreign_keys: set[tuple[tuple[str, ...], str, tuple[str, ...], str | None]] = set()
    checks: set[str] = set()
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint):
            unique_columns.add(tuple(column.name for column in constraint.columns))
            if constraint.name:
                unique_names.add(constraint.name)
        elif isinstance(constraint, ForeignKeyConstraint):
            target_columns = tuple(element.target_fullname.split(".")[-1] for element in constraint.elements)
            target_table = constraint.elements[0].column.table.name if constraint.elements else ""
            foreign_keys.add(
                (
                    tuple(column.name for column in constraint.columns),
                    target_table,
                    target_columns,
                    constraint.ondelete,
                )
            )
        elif isinstance(constraint, CheckConstraint):
            if constraint.name:
                checks.add(str(constraint.name))
    return {
        "columns": columns,
        "indexes": indexes,
        "unique_columns": unique_columns,
        "unique_names": unique_names,
        "foreign_keys": foreign_keys,
        "checks": checks,
        "primary_key": tuple(column.name for column in table.primary_key.columns),
    }


def _expected_schema(
    *,
    include_stage7: bool = True,
    include_stage8: bool = True,
    include_stage82: bool = True,
    include_stage83: bool = True,
    include_stage815: bool = True,
) -> dict[str, dict[str, object]]:
    excluded = set()
    if not include_stage7:
        excluded.update(STAGE7_TABLES)
    if not include_stage8:
        excluded.update(STAGE8_TABLES)
    else:
        if not include_stage82:
            excluded.update(STAGE82_TABLES)
        if not include_stage83:
            excluded.update(STAGE83_TABLES)
        if not include_stage815:
            excluded.update(STAGE815_TABLES)
    schema: dict[str, dict[str, object]] = {}
    for table in Base.metadata.sorted_tables:
        if table.name in excluded:
            continue
        expected = _expected_table_schema(table)
        if table.name == "video_metadata_snapshots" and not include_stage8:
            # Pre-0012 backups legitimately lack the Stage 8.1 nullable
            # columns; they must remain verifiable after upgrading the code.
            columns = dict(expected["columns"])  # type: ignore[arg-type]
            for column_name in _STAGE8_METADATA_COLUMNS:
                columns.pop(column_name, None)
            expected = dict(expected)
            expected["columns"] = columns
        if not include_stage815 and table.name in _STAGE815_COLUMNS:
            columns = dict(expected["columns"])  # type: ignore[arg-type]
            for column_name in _STAGE815_COLUMNS[table.name]:
                columns.pop(column_name, None)
            expected = dict(expected)
            expected["columns"] = columns
        schema[table.name] = expected
    return schema


def _open_for_read(path: Path) -> sqlite3.Connection:
    """Open SQLite read-only without modifying source WAL/SHM sidecars.

    ``mode=ro`` is preferred for rollback-journal databases and self-contained
    backups. If a WAL database cannot be opened read-only because its sidecar
    mapping is unavailable, fall back to a normal query-only connection so
    committed WAL frames remain readable; source sidecars are never deleted or
    checkpointed by our code.
    """

    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30.0)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return connection
    except sqlite3.OperationalError:
        try:
            connection.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        connection = sqlite3.connect(str(path), timeout=30.0)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection


def _open_snapshot_source(path: Path) -> sqlite3.Connection:
    """Open source connection for the online backup API.

    A normal connection is required so SQLite can read committed WAL frames;
    ``query_only`` prevents any accidental write from our code. Source sidecar
    files are left untouched.
    """

    connection = sqlite3.connect(str(path), timeout=30.0)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=30000")
    except BaseException:
        connection.close()
        raise
    return connection


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _schema_version(connection: sqlite3.Connection, tables: set[str]) -> str | None:
    if "alembic_version" not in tables:
        return None
    rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise ValueError("alembic_version must contain exactly one row")
    return str(rows[0][0]) if rows[0][0] is not None else None


def _table_count_and_checksum(
    connection: sqlite3.Connection, table_name: str
) -> tuple[int, str]:
    cursor = connection.execute(f'SELECT * FROM "{table_name}"')
    column_names = [str(item[0]) for item in cursor.description or []]
    rows: list[str] = []
    for row in cursor:
        encoded = json.dumps(
            list(row), sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        )
        rows.append(encoded)
    rows.sort()
    digest = hashlib.sha256()
    digest.update(("\x1f".join(column_names)).encode("utf-8"))
    for encoded in rows:
        digest.update(b"\n")
        digest.update(encoded.encode("utf-8"))
    return len(rows), digest.hexdigest()


def _counts_and_checksums(
    connection: sqlite3.Connection, tables: list[str] | tuple[str, ...]
) -> tuple[dict[str, int], dict[str, str]]:
    counts: dict[str, int] = {}
    checksums: dict[str, str] = {}
    for table_name in tables:
        count, checksum = _table_count_and_checksum(connection, table_name)
        counts[table_name] = count
        checksums[table_name] = checksum
    return counts, checksums


def _actual_table_schema(
    connection: sqlite3.Connection, table_name: str, sql_text: str | None
) -> dict[str, object]:
    columns: dict[str, tuple[str, bool, bool]] = {}
    primary_key: list[tuple[int, str]] = []
    for row in connection.execute(f'PRAGMA table_info("{table_name}")'):
        _cid, name, declared_type, notnull, _default, pk = row
        columns[str(name)] = (
            _normalize_type(declared_type),
            not bool(notnull),
            bool(pk),
        )
        if int(pk or 0) > 0:
            primary_key.append((int(pk), str(name)))
    primary_key.sort()

    indexes: dict[str, tuple[tuple[str, ...], bool]] = {}
    unique_columns: set[tuple[str, ...]] = set()
    unique_names: set[str] = set()
    for row in connection.execute(f'PRAGMA index_list("{table_name}")'):
        _seq, index_name, unique, origin, _partial = row
        index_name = str(index_name)
        index_columns = tuple(
            str(info[2])
            for info in connection.execute(f'PRAGMA index_info("{index_name}")')
            if info[2] is not None
        )
        if origin == "c":
            indexes[index_name] = (index_columns, bool(unique))
        elif origin == "u":
            unique_columns.add(index_columns)
            if not index_name.startswith("sqlite_autoindex_"):
                unique_names.add(index_name)
    # Named UNIQUE constraints are preserved in DDL text by our migrations.
    if sql_text:
        for match in re.finditer(
            r"CONSTRAINT\s+[\"`\[]?(?P<name>[A-Za-z0-9_]+)[\"`\]]?\s+UNIQUE\b",
            sql_text,
            re.IGNORECASE,
        ):
            unique_names.add(match.group("name"))
        expected_unique_sql = sql_text
    else:
        expected_unique_sql = ""

    foreign_keys: set[tuple[tuple[str, ...], str, tuple[str, ...], str | None]] = set()
    grouped: dict[int, list[tuple]] = {}
    for row in connection.execute(f'PRAGMA foreign_key_list("{table_name}")'):
        grouped.setdefault(int(row[0]), []).append(row)
    for rows in grouped.values():
        rows.sort(key=lambda row: int(row[1]))
        from_columns = tuple(str(row[3]) for row in rows)
        target_table = str(rows[0][2])
        target_columns = tuple(str(row[4]) for row in rows)
        on_delete = str(rows[0][6]).upper()
        if on_delete == "NO ACTION":
            on_delete = None  # type: ignore[assignment]
        foreign_keys.add((from_columns, target_table, target_columns, on_delete))

    checks = set()
    if sql_text:
        checks = {match.group("name") for match in _CHECK_NAME_RE.finditer(sql_text)}
    return {
        "columns": columns,
        "indexes": indexes,
        "unique_columns": unique_columns,
        "unique_names": unique_names,
        "foreign_keys": foreign_keys,
        "checks": checks,
        "primary_key": tuple(name for _order, name in primary_key),
        "sql": expected_unique_sql,
    }


def _validate_schema(
    connection: sqlite3.Connection,
    tables: set[str],
    *,
    stage6_only: bool = False,
    expected_schema_version: str | None = None,
) -> str | None:
    legacy_schema = expected_schema_version in {"0009", "0010"}
    include_stage8 = expected_schema_version not in {"0009", "0010", "0011"}
    include_stage82 = expected_schema_version not in {
        "0009",
        "0010",
        "0011",
        "0012",
    }
    include_stage83 = expected_schema_version not in {
        "0009",
        "0010",
        "0011",
        "0012",
        "0013",
    }
    include_stage815 = expected_schema_version not in {
        "0009",
        "0010",
        "0011",
        "0012",
        "0013",
        "0014",
    }
    expected = _expected_schema(
        include_stage7=not legacy_schema,
        include_stage8=include_stage8,
        include_stage82=include_stage82,
        include_stage83=include_stage83,
        include_stage815=include_stage815,
    )
    if stage6_only:
        required_stage6 = list(STAGE6_TABLES)
        missing_stage6 = [name for name in required_stage6 if name not in tables]
        if missing_stage6:
            raise ValueError(
                "Backup is missing Stage 6 tables: " + ", ".join(missing_stage6)
            )
    missing = [name for name in expected if name not in tables]
    if missing:
        raise ValueError("Backup is missing expected tables: " + ", ".join(missing))

    schema_rows = {
        str(row[0]): row[1]
        for row in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table'"
        )
    }
    legacy_0009 = expected_schema_version == "0009"
    for table_name, expected_table in expected.items():
        actual = _actual_table_schema(connection, table_name, schema_rows.get(table_name))
        if actual["columns"] != expected_table["columns"]:
            missing_cols = sorted(set(expected_table["columns"]) - set(actual["columns"]))
            extra_cols = sorted(set(actual["columns"]) - set(expected_table["columns"]))
            mismatched = sorted(
                name
                for name in set(expected_table["columns"]).intersection(actual["columns"])
                if expected_table["columns"][name] != actual["columns"][name]
            )
            details = []
            if missing_cols:
                details.append("missing columns=" + ",".join(missing_cols))
            if extra_cols:
                details.append("extra columns=" + ",".join(extra_cols))
            if mismatched:
                details.append("type/nullability mismatch=" + ",".join(mismatched))
            raise ValueError(
                f"Backup schema mismatch for table {table_name}: "
                + "; ".join(details)
            )
        if actual["primary_key"] != expected_table["primary_key"]:
            raise ValueError(
                f"Backup primary key mismatch for table {table_name}: "
                f"expected {expected_table['primary_key']}, got {actual['primary_key']}"
            )
        if actual["indexes"] != expected_table["indexes"]:
            raise ValueError(
                f"Backup index mismatch for table {table_name}: "
                f"expected {sorted(expected_table['indexes'])}, got {sorted(actual['indexes'])}"
            )
        if actual["unique_columns"] != expected_table["unique_columns"]:
            raise ValueError(
                f"Backup unique constraint mismatch for table {table_name}"
            )
        expected_unique_names = set(expected_table["unique_names"])
        if expected_unique_names and not expected_unique_names.issubset(
            actual["unique_names"]
        ):
            missing_names = sorted(expected_unique_names - actual["unique_names"])
            raise ValueError(
                f"Backup named unique constraint mismatch for table {table_name}: "
                + ", ".join(missing_names)
            )
        if actual["foreign_keys"] != expected_table["foreign_keys"]:
            raise ValueError(
                f"Backup foreign key mismatch for table {table_name}: "
                f"expected {sorted(expected_table['foreign_keys'], key=str)}, "
                f"got {sorted(actual['foreign_keys'], key=str)}"
            )
        expected_checks = set() if legacy_0009 else set(expected_table["checks"])
        if not expected_checks.issubset(actual["checks"]):
            missing_checks = sorted(expected_checks - actual["checks"])
            raise ValueError(
                f"Backup check constraint mismatch for table {table_name}: "
                + ", ".join(missing_checks)
            )
    return _schema_version(connection, tables)


def verify_stage6_backup(
    backup_path: str | Path,
    *,
    expected_counts: dict[str, int] | None = None,
    expected_checksums: dict[str, str] | None = None,
) -> dict[str, object]:
    """Verify a full Stage 6 schema backup (integrity, schema 0009+, data)."""

    path = Path(backup_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Backup file does not exist: {path}")
    connection = _open_for_read(path)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            raise ValueError(f"Backup integrity check failed: {integrity}")
        tables = _table_names(connection)
        version = _schema_version(connection, tables)
        if version is None:
            raise ValueError("Backup has no alembic_version schema revision")
        if version not in STAGE6_SCHEMA_VERSIONS:
            if any(name not in tables for name in STAGE6_TABLES):
                missing_stage6 = [name for name in STAGE6_TABLES if name not in tables]
                raise ValueError(
                    "Backup is missing Stage 6 tables: " + ", ".join(missing_stage6)
                )
            raise ValueError(
                f"Backup schema version {version!r} is not a Stage 6 schema "
                f"({', '.join(sorted(STAGE6_SCHEMA_VERSIONS))})"
            )
        _validate_schema(
            connection,
            tables,
            stage6_only=True,
            expected_schema_version=version,
        )
        counts, checksums = _counts_and_checksums(connection, STAGE6_TABLES)
        if expected_counts is not None and counts != expected_counts:
            raise ValueError(
                f"Backup row counts differ from source: expected {expected_counts}, got {counts}"
            )
        if expected_checksums is not None and checksums != expected_checksums:
            raise ValueError("Backup table checksums differ from source")
        return {
            "path": str(path),
            "integrity_check": "ok",
            "schema_version": version,
            "table_counts": counts,
            "table_checksums": checksums,
            "backup_kind": "stage6_downgrade",
        }
    finally:
        connection.close()


def _remove_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            sidecar.unlink(missing_ok=True)


def _copy_sqlite_snapshot(source_path: Path, temp_path: Path) -> None:
    source_connection = _open_snapshot_source(source_path)
    destination_connection = None
    try:
        destination_connection = sqlite3.connect(str(temp_path), timeout=30.0)
        source_connection.backup(destination_connection)
        destination_connection.execute("PRAGMA journal_mode=DELETE")
        destination_connection.commit()
        destination_connection.close()
        destination_connection = None
    finally:
        if destination_connection is not None:
            destination_connection.close()
        source_connection.close()
    # A rollback-journal snapshot is self-contained; sidecars must not remain.
    _remove_sidecars(temp_path)


def _create_backup_file(
    source_path: Path,
    destination: Path,
    *,
    overwrite: bool,
) -> Path:
    if destination == source_path:
        raise ValueError("Backup destination must differ from the source database")
    if destination.exists() and not overwrite:
        raise FileExistsError(f"Backup destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temp_name = tempfile.mkstemp(
        prefix=".backup_",
        suffix=".sqlite.tmp",
        dir=str(destination.parent),
    )
    os.close(file_descriptor)
    temp_path = Path(temp_name)
    try:
        _copy_sqlite_snapshot(source_path, temp_path)
    except BaseException:
        _remove_sidecars(temp_path)
        temp_path.unlink(missing_ok=True)
        raise
    return temp_path


def create_database_backup(
    database: Database | str | Path,
    output_path: str | Path,
    *,
    overwrite: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> dict[str, object]:
    """Create a verified full SQLite backup before any migration.

    This is the generic migration-safety backup: it does not require Stage 6
    tables to exist. WAL content is captured through SQLite's online backup
    API; source sidecars are never modified or deleted and the destination is
    a self-contained rollback-journal database.
    """

    source_path = _sqlite_path_from_database(database)
    destination = Path(output_path).expanduser().resolve()
    temp_path = _create_backup_file(source_path, destination, overwrite=overwrite)
    try:
        source_connection = _open_snapshot_source(source_path)
        try:
            source_tables = sorted(_table_names(source_connection))
            all_tables = [
                name for name in source_tables if not name.startswith("sqlite_")
            ]
            source_counts, source_checksums = _counts_and_checksums(
                source_connection, all_tables
            )
            source_integrity = source_connection.execute(
                "PRAGMA integrity_check"
            ).fetchone()
            if not source_integrity or str(source_integrity[0]).lower() != "ok":
                raise ValueError("Source database integrity check failed")
            source_version = _schema_version(source_connection, set(source_tables))
        finally:
            source_connection.close()

        backup_connection = _open_for_read(temp_path)
        try:
            backup_integrity = backup_connection.execute(
                "PRAGMA integrity_check"
            ).fetchone()
            if not backup_integrity or str(backup_integrity[0]).lower() != "ok":
                raise ValueError(
                    f"Backup integrity check failed: {backup_integrity}"
                )
            backup_tables = _table_names(backup_connection)
            if not set(all_tables).issubset(backup_tables):
                raise ValueError("Backup is missing tables present in source")
            backup_counts, backup_checksums = _counts_and_checksums(
                backup_connection, all_tables
            )
            if backup_counts != source_counts or backup_checksums != source_checksums:
                raise ValueError(
                    "Backup snapshot does not match source tables/rows/checksums"
                )
            backup_version = _schema_version(backup_connection, backup_tables)
        finally:
            backup_connection.close()

        if overwrite:
            if destination.exists():
                _remove_sidecars(destination)
            os.replace(temp_path, destination)
        else:
            if destination.exists():
                raise FileExistsError(
                    f"Backup destination already exists: {destination}"
                )
            os.replace(temp_path, destination)
        return {
            "path": str(destination),
            "source_database": str(source_path),
            "integrity_check": "ok",
            "schema_version": backup_version or source_version,
            "table_counts": backup_counts,
            "table_checksums": backup_checksums,
            "backup_kind": "database_migration",
            "created_at": to_utc(clock()).isoformat(),
        }
    finally:
        _remove_sidecars(temp_path)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def create_stage6_backup(
    database: Database | str | Path,
    output_path: str | Path,
    *,
    overwrite: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> dict[str, object]:
    """Create a verified Stage 6 schema backup explicitly used before downgrade.

    Unlike :func:`create_database_backup`, this requires the source and the
    backup to contain the complete expected SQLite schema (tables, columns,
    types, indexes, foreign keys, unique/check constraints, schema version)
    and compares Stage 6 row counts and checksums.
    """

    source_path = _sqlite_path_from_database(database)
    verify_stage6_backup(source_path)

    source_connection = _open_snapshot_source(source_path)
    try:
        source_counts, source_checksums = _counts_and_checksums(
            source_connection, STAGE6_TABLES
        )
    finally:
        source_connection.close()

    destination = Path(output_path).expanduser().resolve()
    temp_path = _create_backup_file(source_path, destination, overwrite=overwrite)
    try:
        verification = verify_stage6_backup(
            temp_path,
            expected_counts=source_counts,
            expected_checksums=source_checksums,
        )
        if overwrite:
            if destination.exists():
                _remove_sidecars(destination)
            os.replace(temp_path, destination)
        else:
            if destination.exists():
                raise FileExistsError(
                    f"Backup destination already exists: {destination}"
                )
            os.replace(temp_path, destination)
        verification["path"] = str(destination)
        verification["source_database"] = str(source_path)
        verification["backup_kind"] = "stage6_downgrade"
        verification["created_at"] = to_utc(clock()).isoformat()
        return verification
    finally:
        _remove_sidecars(temp_path)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
