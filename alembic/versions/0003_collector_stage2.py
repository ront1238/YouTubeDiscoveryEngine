"""Stage 2 collector: search profiles, hits, rich video metadata, run accounting.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEFAULT_SEARCH_QUERIES = (
    "viral challenge",
    "AI animation",
    "gaming challenge",
    "documentary story",
    "personal finance",
    "science explained",
    "satisfying video",
    "storytime",
    "shorts viral",
    "animation",
    "history documentary",
    "business case study",
)

RUN_COUNTER_COLUMNS = (
    "search_list_calls",
    "videos_list_calls",
    "channels_list_calls",
    "search_queries_processed",
    "search_pages_fetched",
    "videos_found",
    "videos_new",
    "videos_updated",
    "channels_processed",
    "items_skipped",
)

VIDEO_COLUMNS = (
    "duration_seconds",
    "default_language",
    "default_audio_language",
    "category_id",
    "live_broadcast_content",
    "definition",
    "has_captions",
    "licensed_content",
    "embeddable",
    "tags",
    "topic_categories",
    "format",
    "format_is_estimate",
)


def upgrade() -> None:
    op.create_table(
        "search_queries",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("phrase", sa.Text(), nullable=False),
        sa.Column("language", sa.String(length=16), nullable=True),
        sa.Column("region", sa.String(length=2), nullable=True),
        sa.Column("published_within_days", sa.Integer(), nullable=True),
        sa.Column("order", sa.String(length=16), nullable=False, server_default="date"),
        sa.Column("category_id", sa.String(length=16), nullable=True),
        sa.Column("content_type", sa.String(length=16), nullable=False, server_default="any"),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_search_queries_active", "search_queries", ["active"])

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    search_queries = sa.table(
        "search_queries",
        sa.column("phrase", sa.Text()),
        sa.column("language", sa.String(length=16)),
        sa.column("region", sa.String(length=2)),
        sa.column("published_within_days", sa.Integer()),
        sa.column("order", sa.String(length=16)),
        sa.column("category_id", sa.String(length=16)),
        sa.column("content_type", sa.String(length=16)),
        sa.column("active", sa.Boolean()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(
        search_queries,
        [
            {
                "phrase": phrase,
                "language": "en",
                "region": None,
                "published_within_days": None,
                "order": "date",
                "category_id": None,
                "content_type": "any",
                "active": True,
                "created_at": now,
                "updated_at": now,
            }
            for phrase in DEFAULT_SEARCH_QUERIES
        ],
    )

    op.add_column(
        "channels",
        sa.Column("tracked", sa.Boolean(), nullable=False, server_default=sa.text("1")),
    )

    op.add_column("videos", sa.Column("duration_seconds", sa.Integer(), nullable=True))
    op.add_column("videos", sa.Column("default_language", sa.String(length=16), nullable=True))
    op.add_column("videos", sa.Column("default_audio_language", sa.String(length=16), nullable=True))
    op.add_column("videos", sa.Column("category_id", sa.String(length=16), nullable=True))
    op.add_column("videos", sa.Column("live_broadcast_content", sa.String(length=16), nullable=True))
    op.add_column("videos", sa.Column("definition", sa.String(length=8), nullable=True))
    op.add_column("videos", sa.Column("has_captions", sa.Boolean(), nullable=True))
    op.add_column("videos", sa.Column("licensed_content", sa.Boolean(), nullable=True))
    op.add_column("videos", sa.Column("embeddable", sa.Boolean(), nullable=True))
    op.add_column("videos", sa.Column("tags", sa.JSON(), nullable=True))
    op.add_column("videos", sa.Column("topic_categories", sa.JSON(), nullable=True))
    op.add_column(
        "videos",
        sa.Column("format", sa.String(length=16), nullable=False, server_default="unknown"),
    )
    op.add_column(
        "videos",
        sa.Column(
            "format_is_estimate",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )

    for column_name in RUN_COUNTER_COLUMNS:
        op.add_column(
            "collection_runs",
            sa.Column(column_name, sa.Integer(), nullable=False, server_default=sa.text("0")),
        )

    with op.batch_alter_table("search_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("search_query_id", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("pages_fetched", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )
        batch_op.add_column(
            sa.Column("status", sa.String(length=16), nullable=False, server_default="completed")
        )
        batch_op.add_column(sa.Column("error", sa.Text(), nullable=True))
        batch_op.create_index("ix_search_runs_search_query_id", ["search_query_id"], unique=False)
        batch_op.create_foreign_key(
            "fk_search_runs_search_query_id",
            "search_queries",
            ["search_query_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_table(
        "video_search_hits",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("search_run_id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=True),
        sa.Column("page_number", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["search_run_id"],
            ["search_runs.id"],
            name="fk_video_search_hits_search_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.video_id"],
            name="fk_video_search_hits_video_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("search_run_id", "video_id", name="uq_video_search_hits_run_video"),
    )
    op.create_index("ix_video_search_hits_video_id", "video_search_hits", ["video_id"])


def downgrade() -> None:
    op.drop_index("ix_video_search_hits_video_id", table_name="video_search_hits")
    op.drop_table("video_search_hits")

    with op.batch_alter_table("search_runs", schema=None) as batch_op:
        batch_op.drop_constraint("fk_search_runs_search_query_id", type_="foreignkey")
        batch_op.drop_index("ix_search_runs_search_query_id")
        batch_op.drop_column("error")
        batch_op.drop_column("status")
        batch_op.drop_column("pages_fetched")
        batch_op.drop_column("search_query_id")

    with op.batch_alter_table("collection_runs", schema=None) as batch_op:
        for column_name in reversed(RUN_COUNTER_COLUMNS):
            batch_op.drop_column(column_name)

    with op.batch_alter_table("videos", schema=None) as batch_op:
        for column_name in reversed(VIDEO_COLUMNS):
            batch_op.drop_column(column_name)

    with op.batch_alter_table("channels", schema=None) as batch_op:
        batch_op.drop_column("tracked")

    op.drop_index("ix_search_queries_active", table_name="search_queries")
    op.drop_table("search_queries")
