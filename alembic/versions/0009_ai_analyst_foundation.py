"""Stage 6.1: AI Analyst foundation tables (runs, analyses, concepts, links, ledger).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-26
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ai_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_key", sa.String(length=64), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("batch_id", sa.String(length=36), nullable=True),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("analysis_type", sa.String(length=32), nullable=False),
        sa.Column("target_type", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.String(length=64), nullable=False),
        sa.Column("target_key", sa.String(length=128), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("schema_version", sa.String(length=32), nullable=False),
        sa.Column(
            "mode",
            sa.String(length=16),
            nullable=False,
            server_default="deterministic",
        ),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("prompt_version", sa.String(length=32), nullable=True),
        sa.Column(
            "analysis_language",
            sa.String(length=16),
            nullable=False,
            server_default="ru",
        ),
        sa.Column("concept_language", sa.String(length=16), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="running",
        ),
        sa.Column("parameters", sa.JSON(), nullable=True),
        sa.Column("evidence_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("requested_scope", sa.JSON(), nullable=True),
        sa.Column(
            "analyses_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "ai_calls_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("estimated_cost", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("cost_currency", sa.String(length=8), nullable=True),
        sa.Column("cost_status", sa.String(length=32), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_key", "attempt", name="uq_ai_runs_run_key_attempt"),
    )
    op.create_index("ix_ai_runs_run_key", "ai_runs", ["run_key"])
    op.create_index("ix_ai_runs_as_of", "ai_runs", ["as_of"])
    op.create_index("ix_ai_runs_status", "ai_runs", ["status"])
    op.create_index("ix_ai_runs_batch_id", "ai_runs", ["batch_id"])

    op.create_table(
        "ai_analyses",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ai_run_id", sa.Integer(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("confidence", sa.JSON(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("provenance", sa.JSON(), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["ai_run_id"],
            ["ai_runs.id"],
            name="fk_ai_analyses_ai_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ai_run_id", name="uq_ai_analyses_ai_run_id"),
    )
    op.create_index("ix_ai_analyses_created_at", "ai_analyses", ["created_at"])

    op.create_table(
        "ai_concepts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("concept_key", sa.String(length=64), nullable=False),
        sa.Column(
            "concept_key_version",
            sa.String(length=16),
            nullable=False,
            server_default="concept-key-v1",
        ),
        sa.Column("concept_language", sa.String(length=16), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("target_audience", sa.JSON(), nullable=True),
        sa.Column("format_description", sa.Text(), nullable=True),
        sa.Column("core_mechanic", sa.Text(), nullable=True),
        sa.Column("estimated_duration", sa.JSON(), nullable=True),
        sa.Column("production_method", sa.JSON(), nullable=True),
        sa.Column("differentiation", sa.Text(), nullable=True),
        sa.Column("differentiation_axes", sa.JSON(), nullable=True),
        sa.Column("elements_from_observed_patterns", sa.JSON(), nullable=True),
        sa.Column("hypothesis_elements", sa.JSON(), nullable=True),
        sa.Column("supporting_evidence", sa.JSON(), nullable=True),
        sa.Column("risks", sa.JSON(), nullable=True),
        sa.Column("content_dependencies", sa.JSON(), nullable=True),
        sa.Column("priority_analysis_id", sa.Integer(), nullable=True),
        sa.Column("priority_score", sa.Float(), nullable=True),
        sa.Column("priority_confidence", sa.Float(), nullable=True),
        sa.Column(
            "priority_qualitative_confidence", sa.String(length=16), nullable=True
        ),
        sa.Column("priority_components", sa.JSON(), nullable=True),
        sa.Column("priority_weights", sa.JSON(), nullable=True),
        sa.Column("priority_category", sa.String(length=24), nullable=True),
        sa.Column("priority_history", sa.JSON(), nullable=True),
        sa.Column("similarity_warning", sa.JSON(), nullable=True),
        sa.Column("similarity_warning_history", sa.JSON(), nullable=True),
        sa.Column(
            "manual_review_status",
            sa.String(length=16),
            nullable=False,
            server_default="unreviewed",
        ),
        sa.Column("manual_review_notes", sa.Text(), nullable=True),
        sa.Column("differentiation_review", sa.JSON(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["priority_analysis_id"],
            ["ai_analyses.id"],
            name="fk_ai_concepts_priority_analysis_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("concept_key", name="uq_ai_concepts_concept_key"),
    )
    op.create_index(
        "ix_ai_concepts_priority_score", "ai_concepts", ["priority_score"]
    )
    op.create_index(
        "ix_ai_concepts_priority_category", "ai_concepts", ["priority_category"]
    )
    op.create_index(
        "ix_ai_concepts_manual_review_status",
        "ai_concepts",
        ["manual_review_status"],
    )
    op.create_index(
        "ix_ai_concepts_concept_key_version",
        "ai_concepts",
        ["concept_key_version"],
    )

    op.create_table(
        "ai_llm_calls",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("ai_run_id", sa.Integer(), nullable=True),
        sa.Column("ai_analysis_id", sa.Integer(), nullable=True),
        sa.Column("budget_day", sa.String(length=10), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=True),
        sa.Column("task", sa.String(length=32), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("response_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="reserved",
        ),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "reserved_requests",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "reserved_input_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "reserved_output_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("reserved_cost", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column("actual_requests", sa.Integer(), nullable=True),
        sa.Column("actual_input_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_output_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_cost", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column(
            "usage_estimated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "input_bound_mode",
            sa.String(length=24),
            nullable=False,
            server_default="byte_upper_bound",
        ),
        sa.Column(
            "strict_token_bound",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "outcome_unknown",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "outcome_was_unknown",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "reconciliation_pending",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "late_response_received",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("unknown_reason", sa.String(length=64), nullable=True),
        sa.Column("terminal_reason", sa.String(length=64), nullable=True),
        sa.Column(
            "reservation_overrun",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "overrun_input_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "overrun_output_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("overrun_cost", sa.Numeric(precision=18, scale=6), nullable=True),
        sa.Column(
            "budget_limit_exceeded",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "duplicate_late_response_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("reported_usage", sa.JSON(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("finish_reason", sa.String(length=32), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_sanitized", sa.Text(), nullable=True),
        sa.Column("metadata", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["ai_run_id"],
            ["ai_runs.id"],
            name="fk_ai_llm_calls_ai_run_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["ai_analysis_id"],
            ["ai_analyses.id"],
            name="fk_ai_llm_calls_ai_analysis_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_ai_llm_calls_budget_day_status",
        "ai_llm_calls",
        ["budget_day", "status"],
    )
    op.create_index("ix_ai_llm_calls_expires_at", "ai_llm_calls", ["expires_at"])
    op.create_index(
        "ix_ai_llm_calls_request_hash", "ai_llm_calls", ["request_hash"]
    )
    op.create_index("ix_ai_llm_calls_ai_run_id", "ai_llm_calls", ["ai_run_id"])

    op.create_table(
        "ai_analysis_concepts",
        sa.Column("concept_id", sa.Integer(), nullable=False),
        sa.Column("analysis_id", sa.Integer(), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "role",
            sa.String(length=16),
            nullable=False,
            server_default="generated",
        ),
        sa.Column("analysis_snapshot", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(
            ["concept_id"],
            ["ai_concepts.id"],
            name="fk_ai_analysis_concepts_concept_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["ai_analyses.id"],
            name="fk_ai_analysis_concepts_analysis_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("concept_id", "analysis_id"),
    )
    op.create_index(
        "ix_ai_analysis_concepts_analysis_id",
        "ai_analysis_concepts",
        ["analysis_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_ai_analysis_concepts_analysis_id", table_name="ai_analysis_concepts"
    )
    op.drop_table("ai_analysis_concepts")

    op.drop_index("ix_ai_llm_calls_ai_run_id", table_name="ai_llm_calls")
    op.drop_index("ix_ai_llm_calls_request_hash", table_name="ai_llm_calls")
    op.drop_index("ix_ai_llm_calls_expires_at", table_name="ai_llm_calls")
    op.drop_index("ix_ai_llm_calls_budget_day_status", table_name="ai_llm_calls")
    op.drop_table("ai_llm_calls")

    op.drop_index("ix_ai_concepts_concept_key_version", table_name="ai_concepts")
    op.drop_index("ix_ai_concepts_manual_review_status", table_name="ai_concepts")
    op.drop_index("ix_ai_concepts_priority_category", table_name="ai_concepts")
    op.drop_index("ix_ai_concepts_priority_score", table_name="ai_concepts")
    op.drop_table("ai_concepts")

    op.drop_index("ix_ai_analyses_created_at", table_name="ai_analyses")
    op.drop_table("ai_analyses")

    op.drop_index("ix_ai_runs_batch_id", table_name="ai_runs")
    op.drop_index("ix_ai_runs_status", table_name="ai_runs")
    op.drop_index("ix_ai_runs_as_of", table_name="ai_runs")
    op.drop_index("ix_ai_runs_run_key", table_name="ai_runs")
    op.drop_table("ai_runs")
