"""Stage 7: local continuous monitoring state, cycles, alerts and Telegram updates.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "monitor_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "monitoring_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_command", sa.String(length=64), nullable=True),
        sa.Column("last_command_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_cycle_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_cycle_finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_cycle_status", sa.String(length=24), nullable=True),
        sa.Column(
            "last_successful_collection_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column("next_cycle_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_telegram_error", sa.Text(), nullable=True),
        sa.Column(
            "last_telegram_error_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("quota_blocked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("quota_blocked_kind", sa.String(length=32), nullable=True),
        sa.Column("last_quota_notice_day", sa.String(length=10), nullable=True),
        sa.Column("last_quota_notice_kind", sa.String(length=32), nullable=True),
        sa.Column("last_alert_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "cycles_total",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "cycles_failed",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "consecutive_failures",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "alerts_sent_total",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "alerts_failed_total",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("settings_snapshot", sa.JSON(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "monitor_cycles",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="running",
        ),
        sa.Column(
            "trigger",
            sa.String(length=24),
            nullable=False,
            server_default="scheduled",
        ),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "videos_found",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "videos_new",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "videos_updated",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "channels_processed",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "alerts_created",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "alerts_sent",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "alerts_failed",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "quota_exhausted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("youtube_errors", sa.JSON(), nullable=True),
        sa.Column("telegram_errors", sa.JSON(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_monitor_cycles_started_at", "monitor_cycles", ["started_at"])
    op.create_index("ix_monitor_cycles_status", "monitor_cycles", ["status"])

    op.create_table(
        "monitor_alerts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_key", sa.String(length=64), nullable=False),
        sa.Column("alert_key", sa.String(length=160), nullable=False),
        sa.Column("alert_type", sa.String(length=32), nullable=False),
        sa.Column("entity_id", sa.String(length=160), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("message_text", sa.Text(), nullable=False),
        sa.Column("metrics", sa.JSON(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("cycle_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("telegram_message_id", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["cycle_id"],
            ["monitor_cycles.id"],
            name="fk_monitor_alerts_cycle_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "event_key",
            "chat_id",
            name="uq_monitor_alerts_event_chat",
        ),
    )
    op.create_index("ix_monitor_alerts_alert_key", "monitor_alerts", ["alert_key"])
    op.create_index("ix_monitor_alerts_status", "monitor_alerts", ["status"])
    op.create_index(
        "ix_monitor_alerts_next_attempt_at", "monitor_alerts", ["next_attempt_at"]
    )
    op.create_index("ix_monitor_alerts_created_at", "monitor_alerts", ["created_at"])

    op.create_table(
        "monitor_alert_state",
        sa.Column("alert_key", sa.String(length=160), nullable=False),
        sa.Column("alert_type", sa.String(length=32), nullable=False),
        sa.Column("entity_id", sa.String(length=160), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_metrics", sa.JSON(), nullable=True),
        sa.Column(
            "total_sent",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("alert_key"),
    )
    op.create_index(
        "ix_monitor_alert_state_last_sent_at",
        "monitor_alert_state",
        ["last_sent_at"],
    )

    op.create_table(
        "telegram_updates",
        sa.Column("update_id", sa.BigInteger(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=True),
        sa.Column("command", sa.String(length=32), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("update_id"),
    )
    op.create_index(
        "ix_telegram_updates_processed_at", "telegram_updates", ["processed_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_telegram_updates_processed_at", table_name="telegram_updates")
    op.drop_table("telegram_updates")
    op.drop_index(
        "ix_monitor_alert_state_last_sent_at", table_name="monitor_alert_state"
    )
    op.drop_table("monitor_alert_state")
    op.drop_index("ix_monitor_alerts_created_at", table_name="monitor_alerts")
    op.drop_index("ix_monitor_alerts_next_attempt_at", table_name="monitor_alerts")
    op.drop_index("ix_monitor_alerts_status", table_name="monitor_alerts")
    op.drop_index("ix_monitor_alerts_alert_key", table_name="monitor_alerts")
    op.drop_table("monitor_alerts")
    op.drop_index("ix_monitor_cycles_status", table_name="monitor_cycles")
    op.drop_index("ix_monitor_cycles_started_at", table_name="monitor_cycles")
    op.drop_table("monitor_cycles")
    op.drop_table("monitor_state")
