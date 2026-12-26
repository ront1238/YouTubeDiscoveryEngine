"""Normalize schema: SQLAlchemy models, separate stats history, NULL semantics.

Upgrade transforms both a freshly created legacy baseline (revision 0001) and
an existing legacy database without alembic_version. All legacy rows are read
into memory before any DDL is changed, and the migration runs inside Alembic's
transaction so a failure leaves the legacy database intact.

Legacy zero statistics are treated as unknown (NULL): the old code wrote zero
for absent/hidden API values, so a stored legacy zero cannot be distinguished
from a real zero. Positive values are preserved unchanged.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UTC = timezone.utc
LEGACY_TABLES = ("snapshots", "search_runs", "videos", "channels")


# --------------------------------------------------------------------------- helpers


def _parse_utc(value: Any, *, field: str, required: bool = False) -> datetime | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError(f"Legacy database has empty required timestamp: {field}")
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"Cannot parse legacy timestamp {field}={value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _legacy_count(value: Any, *, field: str) -> int | None:
    """Convert a legacy statistic: positive -> int, zero/missing -> NULL."""

    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid legacy count {field}={value!r}")
    try:
        count = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid legacy count {field}={value!r}") from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"Invalid legacy count {field}={value!r}")
    if count < 0:
        raise ValueError(f"Negative legacy count {field}={value!r}")
    return count if count > 0 else None


def _legacy_ts(value: Any) -> str:
    parsed = _parse_utc(value, field="timestamp", required=True)
    assert parsed is not None
    return parsed.isoformat()


def _insert_rows(
    conn: sa.Connection,
    table: sa.Table,
    rows: list[dict[str, Any]],
    *,
    auto_id_column: str | None = None,
) -> None:
    if not rows:
        return
    if auto_id_column is None:
        conn.execute(table.insert(), rows)
        return

    explicit = [row for row in rows if row.get(auto_id_column) is not None]
    generated = [
        {key: value for key, value in row.items() if key != auto_id_column}
        for row in rows
        if row.get(auto_id_column) is None
    ]
    if explicit:
        conn.execute(table.insert(), explicit)
    if generated:
        conn.execute(table.insert(), generated)


def _create_legacy_tables() -> None:
    op.create_table(
        "channels",
        sa.Column("channel_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("subscriber_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("video_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("view_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("updated_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("channel_id"),
    )
    op.create_table(
        "videos",
        sa.Column("video_id", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.Text(), nullable=True),
        sa.Column("channel_title", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("duration", sa.Text(), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("view_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("like_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("comment_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("subscriber_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("updated_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("video_id"),
    )
    op.create_table(
        "snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.Text(), nullable=False),
        sa.Column("captured_at", sa.Text(), nullable=False),
        sa.Column("view_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("like_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("comment_count", sa.Integer(), nullable=True, server_default="0"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_snapshots_video_time", "snapshots", ["video_id", "captured_at"])
    op.create_table(
        "search_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column("searched_at", sa.Text(), nullable=False),
        sa.Column("results_count", sa.Integer(), nullable=True, server_default="0"),
        sa.PrimaryKeyConstraint("id"),
    )


def _create_normalized_tables() -> None:
    op.create_table(
        "channels",
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("country", sa.String(length=2), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("channel_id"),
    )

    op.create_table(
        "collection_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("command", sa.String(length=32), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_collection_runs_started_at", "collection_runs", ["started_at"])

    op.create_table(
        "videos",
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=True),
        sa.Column("channel_title", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration", sa.String(length=32), nullable=True),
        sa.Column("video_url", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["channel_id"], ["channels.channel_id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("video_id"),
    )
    op.create_index("ix_videos_channel_id", "videos", ["channel_id"])

    op.create_table(
        "video_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("view_count", sa.BigInteger(), nullable=True),
        sa.Column("like_count", sa.BigInteger(), nullable=True),
        sa.Column("comment_count", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["video_id"], ["videos.video_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["collection_runs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("video_id", "run_id", name="uq_video_snapshots_video_run"),
    )
    op.create_index(
        "ix_video_snapshots_video_captured",
        "video_snapshots",
        ["video_id", "captured_at"],
    )
    op.create_index("ix_video_snapshots_run_id", "video_snapshots", ["run_id"])

    op.create_table(
        "channel_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("subscriber_count", sa.BigInteger(), nullable=True),
        sa.Column("total_views", sa.BigInteger(), nullable=True),
        sa.Column("video_count", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["channel_id"], ["channels.channel_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["collection_runs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("channel_id", "run_id", name="uq_channel_snapshots_channel_run"),
    )
    op.create_index(
        "ix_channel_snapshots_channel_captured",
        "channel_snapshots",
        ["channel_id", "captured_at"],
    )
    op.create_index("ix_channel_snapshots_run_id", "channel_snapshots", ["run_id"])

    op.create_table(
        "search_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("query", sa.Text(), nullable=False),
        sa.Column("searched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("results_count", sa.Integer(), nullable=False),
        sa.Column("collection_run_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["collection_run_id"], ["collection_runs.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_search_runs_collection_run_id", "search_runs", ["collection_run_id"])
    op.create_index("ix_search_runs_searched_at", "search_runs", ["searched_at"])


def _read_legacy(bind: sa.Connection) -> dict[str, list[dict[str, Any]]]:
    queries = {
        "channels": "SELECT * FROM channels ORDER BY channel_id",
        "videos": "SELECT * FROM videos ORDER BY video_id",
        "snapshots": "SELECT * FROM snapshots ORDER BY id",
        "search_runs": "SELECT * FROM search_runs ORDER BY id",
    }
    return {
        name: [dict(row) for row in bind.execute(sa.text(query)).mappings().all()]
        for name, query in queries.items()
    }


def _latest_by(
    rows: list[dict[str, Any]], key: str
) -> dict[Any, dict[str, Any]]:
    latest: dict[Any, dict[str, Any]] = {}
    for row in rows:
        current = latest.get(row[key])
        if current is None or (row["captured_at"], row["id"]) > (
            current["captured_at"],
            current["id"],
        ):
            latest[row[key]] = row
    return latest


def _transform_legacy_to_normalized(
    legacy: Mapping[str, list[dict[str, Any]]], now: datetime
) -> dict[str, list[dict[str, Any]]]:
    channel_rows: list[dict[str, Any]] = []
    channel_snapshot_rows: list[dict[str, Any]] = []
    valid_channel_ids: set[str] = set()

    for row in legacy["channels"]:
        channel_id = row.get("channel_id")
        if not isinstance(channel_id, str) or not channel_id:
            raise ValueError("Legacy channel row has no channel_id")
        valid_channel_ids.add(channel_id)

        updated_raw = _parse_utc(row.get("updated_at"), field="channels.updated_at")
        updated = updated_raw or now
        channel_rows.append(
            {
                "channel_id": channel_id,
                "title": row.get("title"),
                "published_at": _parse_utc(
                    row.get("published_at"), field="channels.published_at"
                ),
                "country": None,
                "created_at": updated,
                "updated_at": updated,
            }
        )

        subscriber_count = _legacy_count(
            row.get("subscriber_count"), field="channels.subscriber_count"
        )
        total_views = _legacy_count(row.get("view_count"), field="channels.view_count")
        video_count = _legacy_count(
            row.get("video_count"), field="channels.video_count"
        )
        if any(
            value is not None
            for value in (subscriber_count, total_views, video_count)
        ):
            channel_snapshot_rows.append(
                {
                    "channel_id": channel_id,
                    "run_id": None,
                    "captured_at": updated,
                    "subscriber_count": subscriber_count,
                    "total_views": total_views,
                    "video_count": video_count,
                }
            )

    video_snapshot_rows: list[dict[str, Any]] = []
    latest_video_snapshot: dict[str, dict[str, Any]] = {}
    for row in legacy["snapshots"]:
        snapshot_id = row.get("id")
        video_id = row.get("video_id")
        if snapshot_id is None or not isinstance(video_id, str) or not video_id:
            raise ValueError("Legacy snapshot row has no id or video_id")
        captured_at = _parse_utc(
            row.get("captured_at"), field="snapshots.captured_at", required=True
        )
        assert captured_at is not None
        snapshot = {
            "id": int(snapshot_id),
            "video_id": video_id,
            "run_id": None,
            "captured_at": captured_at,
            "view_count": _legacy_count(
                row.get("view_count"), field="snapshots.view_count"
            ),
            "like_count": _legacy_count(
                row.get("like_count"), field="snapshots.like_count"
            ),
            "comment_count": _legacy_count(
                row.get("comment_count"), field="snapshots.comment_count"
            ),
        }
        video_snapshot_rows.append(snapshot)
        current = latest_video_snapshot.get(video_id)
        if current is None or (snapshot["captured_at"], snapshot["id"]) > (
            current["captured_at"],
            current["id"],
        ):
            latest_video_snapshot[video_id] = snapshot

    video_rows: list[dict[str, Any]] = []
    for row in legacy["videos"]:
        video_id = row.get("video_id")
        if not isinstance(video_id, str) or not video_id:
            raise ValueError("Legacy video row has no video_id")

        updated_raw = _parse_utc(row.get("updated_at"), field="videos.updated_at")
        updated = updated_raw or now
        channel_id = row.get("channel_id")
        if channel_id not in valid_channel_ids:
            channel_id = None

        video_rows.append(
            {
                "video_id": video_id,
                "channel_id": channel_id,
                "channel_title": row.get("channel_title"),
                "title": row.get("title"),
                "description": row.get("description"),
                "published_at": _parse_utc(
                    row.get("published_at"), field="videos.published_at"
                ),
                "duration": row.get("duration"),
                "video_url": row.get("url"),
                "created_at": updated,
                "updated_at": updated,
            }
        )

        # Preserve the latest video statistics if the legacy videos row is newer
        # than (or missing from) the legacy snapshots table.
        counts = (
            _legacy_count(row.get("view_count"), field="videos.view_count"),
            _legacy_count(row.get("like_count"), field="videos.like_count"),
            _legacy_count(row.get("comment_count"), field="videos.comment_count"),
        )
        if updated_raw is None or not any(value is not None for value in counts):
            continue
        current = latest_video_snapshot.get(video_id)
        current_counts = (
            None
            if current is None
            else (
                current["view_count"],
                current["like_count"],
                current["comment_count"],
            )
        )
        if (
            current is None
            or updated_raw > current["captured_at"]
            or (updated_raw == current["captured_at"] and counts != current_counts)
        ):
            snapshot = {
                "id": None,
                "video_id": video_id,
                "run_id": None,
                "captured_at": updated_raw,
                "view_count": counts[0],
                "like_count": counts[1],
                "comment_count": counts[2],
            }
            video_snapshot_rows.append(snapshot)
            latest_video_snapshot[video_id] = snapshot

    search_run_rows: list[dict[str, Any]] = []
    for row in legacy["search_runs"]:
        search_id = row.get("id")
        if search_id is None:
            raise ValueError("Legacy search_runs row has no id")
        search_rows_count = row.get("results_count")
        if search_rows_count is None:
            search_rows_count = 0
        if isinstance(search_rows_count, bool) or int(search_rows_count) < 0:
            raise ValueError("Invalid legacy search_runs.results_count")
        searched_at = _parse_utc(
            row.get("searched_at"), field="search_runs.searched_at", required=True
        )
        assert searched_at is not None
        query = row.get("query")
        if query is None:
            raise ValueError("Legacy search_runs row has no query")
        search_run_rows.append(
            {
                "id": int(search_id),
                "query": str(query),
                "searched_at": searched_at,
                "results_count": int(search_rows_count),
                "collection_run_id": None,
            }
        )

    return {
        "channels": channel_rows,
        "collection_runs": [],
        "videos": video_rows,
        "video_snapshots": video_snapshot_rows,
        "channel_snapshots": channel_snapshot_rows,
        "search_runs": search_run_rows,
    }


# ----------------------------------------------------------------------------- upgrade


def upgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(UTC)
    legacy = _read_legacy(bind)
    rows = _transform_legacy_to_normalized(legacy, now)

    for table_name in LEGACY_TABLES:
        op.drop_table(table_name)

    _create_normalized_tables()

    metadata = sa.MetaData()
    tables = {
        name: sa.Table(name, metadata, autoload_with=bind)
        for name in (
            "channels",
            "collection_runs",
            "videos",
            "video_snapshots",
            "channel_snapshots",
            "search_runs",
        )
    }

    _insert_rows(bind, tables["channels"], rows["channels"])
    _insert_rows(bind, tables["collection_runs"], rows["collection_runs"])
    _insert_rows(bind, tables["videos"], rows["videos"])
    _insert_rows(
        bind,
        tables["video_snapshots"],
        rows["video_snapshots"],
        auto_id_column="id",
    )
    _insert_rows(
        bind,
        tables["channel_snapshots"],
        rows["channel_snapshots"],
        auto_id_column="id",
    )
    _insert_rows(
        bind,
        tables["search_runs"],
        rows["search_runs"],
        auto_id_column="id",
    )


# --------------------------------------------------------------------------- downgrade


def _build_legacy_rows_from_normalized(
    conn: sa.Connection,
) -> dict[str, list[dict[str, Any]]]:
    metadata = sa.MetaData()
    tables = {
        name: sa.Table(name, metadata, autoload_with=conn)
        for name in (
            "channels",
            "videos",
            "video_snapshots",
            "channel_snapshots",
            "search_runs",
        )
    }

    def read(name: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in conn.execute(sa.select(tables[name])).mappings().all()
        ]

    channels = read("channels")
    videos = read("videos")
    video_snapshots = read("video_snapshots")
    channel_snapshots = read("channel_snapshots")
    search_runs = read("search_runs")

    latest_channel_snapshot = _latest_by(channel_snapshots, "channel_id")
    latest_video_snapshot = _latest_by(video_snapshots, "video_id")

    legacy_channel_rows: list[dict[str, Any]] = []
    for channel in channels:
        snapshot = latest_channel_snapshot.get(channel["channel_id"])
        legacy_channel_rows.append(
            {
                "channel_id": channel["channel_id"],
                "title": channel["title"],
                "published_at": (
                    _legacy_ts(channel["published_at"])
                    if channel["published_at"] is not None
                    else None
                ),
                "subscriber_count": (
                    snapshot["subscriber_count"]
                    if snapshot is not None and snapshot["subscriber_count"] is not None
                    else 0
                ),
                "video_count": (
                    snapshot["video_count"]
                    if snapshot is not None and snapshot["video_count"] is not None
                    else 0
                ),
                "view_count": (
                    snapshot["total_views"]
                    if snapshot is not None and snapshot["total_views"] is not None
                    else 0
                ),
                "updated_at": _legacy_ts(
                    snapshot["captured_at"]
                    if snapshot is not None
                    else channel["updated_at"]
                ),
            }
        )

    legacy_video_rows: list[dict[str, Any]] = []
    for video in videos:
        snapshot = latest_video_snapshot.get(video["video_id"])
        channel_snapshot = latest_channel_snapshot.get(video["channel_id"])
        legacy_video_rows.append(
            {
                "video_id": video["video_id"],
                "channel_id": video["channel_id"],
                "channel_title": video["channel_title"],
                "title": video["title"],
                "description": video["description"],
                "published_at": (
                    _legacy_ts(video["published_at"])
                    if video["published_at"] is not None
                    else None
                ),
                "duration": video["duration"],
                "url": video["video_url"],
                "view_count": (
                    snapshot["view_count"]
                    if snapshot is not None and snapshot["view_count"] is not None
                    else 0
                ),
                "like_count": (
                    snapshot["like_count"]
                    if snapshot is not None and snapshot["like_count"] is not None
                    else 0
                ),
                "comment_count": (
                    snapshot["comment_count"]
                    if snapshot is not None and snapshot["comment_count"] is not None
                    else 0
                ),
                "subscriber_count": (
                    channel_snapshot["subscriber_count"]
                    if channel_snapshot is not None
                    and channel_snapshot["subscriber_count"] is not None
                    else 0
                ),
                "updated_at": _legacy_ts(
                    snapshot["captured_at"]
                    if snapshot is not None
                    else video["updated_at"]
                ),
            }
        )

    legacy_snapshot_rows = [
        {
            "id": snapshot["id"],
            "video_id": snapshot["video_id"],
            "captured_at": _legacy_ts(snapshot["captured_at"]),
            "view_count": (
                snapshot["view_count"] if snapshot["view_count"] is not None else 0
            ),
            "like_count": (
                snapshot["like_count"] if snapshot["like_count"] is not None else 0
            ),
            "comment_count": (
                snapshot["comment_count"] if snapshot["comment_count"] is not None else 0
            ),
        }
        for snapshot in video_snapshots
    ]

    legacy_search_rows = [
        {
            "id": search_run["id"],
            "query": search_run["query"],
            "searched_at": _legacy_ts(search_run["searched_at"]),
            "results_count": search_run["results_count"],
        }
        for search_run in search_runs
    ]

    return {
        "channels": legacy_channel_rows,
        "videos": legacy_video_rows,
        "snapshots": legacy_snapshot_rows,
        "search_runs": legacy_search_rows,
    }


def downgrade() -> None:
    bind = op.get_bind()
    rows = _build_legacy_rows_from_normalized(bind)

    for table_name in (
        "search_runs",
        "channel_snapshots",
        "video_snapshots",
        "videos",
        "collection_runs",
        "channels",
    ):
        op.drop_table(table_name)

    _create_legacy_tables()

    metadata = sa.MetaData()
    tables = {
        name: sa.Table(name, metadata, autoload_with=bind)
        for name in LEGACY_TABLES
    }
    _insert_rows(bind, tables["channels"], rows["channels"])
    _insert_rows(bind, tables["videos"], rows["videos"])
    _insert_rows(bind, tables["snapshots"], rows["snapshots"], auto_id_column="id")
    _insert_rows(bind, tables["search_runs"], rows["search_runs"], auto_id_column="id")
