"""Stage 8.3: viral pattern detection runs, hypotheses, evidence and lineage.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-27
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pattern_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_key", sa.String(length=64), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("algorithm_version", sa.String(length=32), nullable=False),
        sa.Column("input_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("parameters", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("dataset_summary", sa.JSON(), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('completed','partial','failed','insufficient_data')",
            name="ck_pattern_runs_status",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_key", name="uq_pattern_runs_run_key"),
    )
    op.create_index("ix_pattern_runs_as_of", "pattern_runs", ["as_of"])
    op.create_index("ix_pattern_runs_calculated_at", "pattern_runs", ["calculated_at"])

    op.create_table(
        "pattern_hypotheses",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("hypothesis_key", sa.String(length=128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("parent_hypothesis_id", sa.Integer(), nullable=True),
        sa.Column("pattern_run_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("mechanic_type", sa.String(length=32), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column("observed_facts", sa.JSON(), nullable=False),
        sa.Column("association", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("validation_status", sa.String(length=32), nullable=False),
        sa.Column("data_confidence", sa.Float(), nullable=True),
        sa.Column("evidence_confidence", sa.Float(), nullable=True),
        sa.Column("association_strength", sa.Float(), nullable=True),
        sa.Column("replication_confidence", sa.Float(), nullable=True),
        sa.Column("sample_videos", sa.Integer(), nullable=False),
        sa.Column("sample_channels", sa.Integer(), nullable=False),
        sa.Column("supporting_videos", sa.Integer(), nullable=False),
        sa.Column("supporting_channels", sa.Integer(), nullable=False),
        sa.Column("control_videos", sa.Integer(), nullable=False),
        sa.Column("control_channels", sa.Integer(), nullable=False),
        sa.Column(
            "early_signal",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("early_signal_reasons", sa.JSON(), nullable=True),
        sa.Column("limitations", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('preliminary','emerging','supported','weakened','rejected','insufficient_data')",
            name="ck_pattern_hypotheses_status",
        ),
        sa.CheckConstraint("version >= 1", name="ck_pattern_hypotheses_version"),
        sa.CheckConstraint(
            "data_confidence IS NULL OR (data_confidence >= 0.0 AND data_confidence <= 1.0)",
            name="ck_pattern_hypotheses_data_confidence",
        ),
        sa.CheckConstraint(
            "evidence_confidence IS NULL OR (evidence_confidence >= 0.0 AND evidence_confidence <= 1.0)",
            name="ck_pattern_hypotheses_evidence_confidence",
        ),
        sa.CheckConstraint(
            "replication_confidence IS NULL OR (replication_confidence >= 0.0 AND replication_confidence <= 1.0)",
            name="ck_pattern_hypotheses_replication_confidence",
        ),
        sa.CheckConstraint(
            "sample_videos >= 0 AND sample_channels >= 0 AND supporting_videos >= 0 "
            "AND supporting_channels >= 0 AND control_videos >= 0 AND control_channels >= 0",
            name="ck_pattern_hypotheses_counts",
        ),
        sa.ForeignKeyConstraint(
            ["parent_hypothesis_id"],
            ["pattern_hypotheses.id"],
            name="fk_pattern_hypotheses_parent_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["pattern_run_id"],
            ["pattern_runs.id"],
            name="fk_pattern_hypotheses_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "hypothesis_key",
            "version",
            name="uq_pattern_hypotheses_key_version",
        ),
    )
    op.create_index(
        "ix_pattern_hypotheses_key_version",
        "pattern_hypotheses",
        ["hypothesis_key", "version"],
    )
    op.create_index("ix_pattern_hypotheses_status", "pattern_hypotheses", ["status"])
    op.create_index(
        "ix_pattern_hypotheses_run_id", "pattern_hypotheses", ["pattern_run_id"]
    )
    op.create_index(
        "ix_pattern_hypotheses_parent_id",
        "pattern_hypotheses",
        ["parent_hypothesis_id"],
    )

    op.create_table(
        "pattern_observations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("hypothesis_id", sa.Integer(), nullable=False),
        sa.Column("pattern_run_id", sa.Integer(), nullable=False),
        sa.Column("feature_name", sa.String(length=64), nullable=False),
        sa.Column("feature_kind", sa.String(length=16), nullable=False),
        sa.Column("split", sa.String(length=16), nullable=False),
        sa.Column("success_n", sa.Integer(), nullable=False),
        sa.Column("success_channels", sa.Integer(), nullable=False),
        sa.Column("success_support", sa.Integer(), nullable=False),
        sa.Column("success_prevalence", sa.Float(), nullable=True),
        sa.Column("control_n", sa.Integer(), nullable=False),
        sa.Column("control_channels", sa.Integer(), nullable=False),
        sa.Column("control_support", sa.Integer(), nullable=False),
        sa.Column("control_prevalence", sa.Float(), nullable=True),
        sa.Column("prevalence_difference", sa.Float(), nullable=True),
        sa.Column("effect_size", sa.Float(), nullable=True),
        sa.Column("ci_low", sa.Float(), nullable=True),
        sa.Column("ci_high", sa.Float(), nullable=True),
        sa.Column("p_value", sa.Float(), nullable=True),
        sa.Column("adjusted_p_value", sa.Float(), nullable=True),
        sa.Column("robustness", sa.JSON(), nullable=True),
        sa.Column("data_quality", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "split IN ('discovery','holdout','all')",
            name="ck_pattern_observations_split",
        ),
        sa.CheckConstraint(
            "feature_kind IN ('boolean','numeric','categorical')",
            name="ck_pattern_observations_feature_kind",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["pattern_hypotheses.id"],
            name="fk_pattern_observations_hypothesis_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["pattern_run_id"],
            ["pattern_runs.id"],
            name="fk_pattern_observations_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_pattern_observations_hypothesis",
        "pattern_observations",
        ["hypothesis_id"],
    )
    op.create_index(
        "ix_pattern_observations_run_id", "pattern_observations", ["pattern_run_id"]
    )

    op.create_table(
        "pattern_evidence",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("hypothesis_id", sa.Integer(), nullable=False),
        sa.Column("pattern_run_id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=False),
        sa.Column("channel_id", sa.String(length=64), nullable=True),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("group_name", sa.String(length=16), nullable=False),
        sa.Column("feature_name", sa.String(length=64), nullable=False),
        sa.Column("has_feature", sa.Boolean(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "role IN ('supporting','contradicting')",
            name="ck_pattern_evidence_role",
        ),
        sa.CheckConstraint(
            "group_name IN ('fast_growing','control')",
            name="ck_pattern_evidence_group_name",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["pattern_hypotheses.id"],
            name="fk_pattern_evidence_hypothesis_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["pattern_run_id"],
            ["pattern_runs.id"],
            name="fk_pattern_evidence_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.video_id"],
            name="fk_pattern_evidence_video_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_pattern_evidence_hypothesis", "pattern_evidence", ["hypothesis_id"]
    )
    op.create_index(
        "ix_pattern_evidence_run_id", "pattern_evidence", ["pattern_run_id"]
    )

    op.create_table(
        "pattern_counterexamples",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("hypothesis_id", sa.Integer(), nullable=False),
        sa.Column("pattern_run_id", sa.Integer(), nullable=False),
        sa.Column("video_id", sa.String(length=64), nullable=True),
        sa.Column("channel_id", sa.String(length=64), nullable=True),
        sa.Column("category", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("metrics", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "category IN ("
            "'control_with_feature','success_without_feature','dominant_channel',"
            "'topic_dependence','period_dependence','alternative_explanation'"
            ")",
            name="ck_pattern_counterexamples_category",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["pattern_hypotheses.id"],
            name="fk_pattern_counterexamples_hypothesis_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["pattern_run_id"],
            ["pattern_runs.id"],
            name="fk_pattern_counterexamples_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["video_id"],
            ["videos.video_id"],
            name="fk_pattern_counterexamples_video_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_pattern_counterexamples_hypothesis",
        "pattern_counterexamples",
        ["hypothesis_id"],
    )
    op.create_index(
        "ix_pattern_counterexamples_run_id",
        "pattern_counterexamples",
        ["pattern_run_id"],
    )

    op.create_table(
        "pattern_validations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("hypothesis_id", sa.Integer(), nullable=False),
        sa.Column("pattern_run_id", sa.Integer(), nullable=False),
        sa.Column("method", sa.String(length=32), nullable=False),
        sa.Column("split", sa.String(length=16), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=True),
        sa.Column("statistic_name", sa.String(length=32), nullable=True),
        sa.Column("statistic_value", sa.Float(), nullable=True),
        sa.Column("p_value", sa.Float(), nullable=True),
        sa.Column("adjusted_p_value", sa.Float(), nullable=True),
        sa.Column("ci_low", sa.Float(), nullable=True),
        sa.Column("ci_high", sa.Float(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "method IN ('matched_controls','exact_test','welch_t','bootstrap',"
            "'multiple_testing','holdout','sensitivity','channel_independence',"
            "'early_signal')",
            name="ck_pattern_validations_method",
        ),
        sa.CheckConstraint(
            "split IN ('discovery','holdout','all')",
            name="ck_pattern_validations_split",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["pattern_hypotheses.id"],
            name="fk_pattern_validations_hypothesis_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["pattern_run_id"],
            ["pattern_runs.id"],
            name="fk_pattern_validations_run_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_pattern_validations_hypothesis",
        "pattern_validations",
        ["hypothesis_id"],
    )
    op.create_index(
        "ix_pattern_validations_run_id", "pattern_validations", ["pattern_run_id"]
    )

    op.create_table(
        "pattern_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("pattern_run_id", sa.Integer(), nullable=False),
        sa.Column("hypothesis_id", sa.Integer(), nullable=True),
        sa.Column("hypothesis_key", sa.String(length=128), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("data_confidence", sa.Float(), nullable=True),
        sa.Column("evidence_confidence", sa.Float(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["pattern_run_id"],
            ["pattern_runs.id"],
            name="fk_pattern_snapshots_run_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["hypothesis_id"],
            ["pattern_hypotheses.id"],
            name="fk_pattern_snapshots_hypothesis_id",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "pattern_run_id",
            "hypothesis_key",
            name="uq_pattern_snapshots_run_key",
        ),
    )
    op.create_index(
        "ix_pattern_snapshots_key_asof",
        "pattern_snapshots",
        ["hypothesis_key", "as_of"],
    )
    op.create_index(
        "ix_pattern_snapshots_run_id", "pattern_snapshots", ["pattern_run_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_pattern_snapshots_run_id", table_name="pattern_snapshots")
    op.drop_index("ix_pattern_snapshots_key_asof", table_name="pattern_snapshots")
    op.drop_table("pattern_snapshots")

    op.drop_index(
        "ix_pattern_validations_run_id", table_name="pattern_validations"
    )
    op.drop_index(
        "ix_pattern_validations_hypothesis", table_name="pattern_validations"
    )
    op.drop_table("pattern_validations")

    op.drop_index(
        "ix_pattern_counterexamples_run_id", table_name="pattern_counterexamples"
    )
    op.drop_index(
        "ix_pattern_counterexamples_hypothesis", table_name="pattern_counterexamples"
    )
    op.drop_table("pattern_counterexamples")

    op.drop_index("ix_pattern_evidence_run_id", table_name="pattern_evidence")
    op.drop_index("ix_pattern_evidence_hypothesis", table_name="pattern_evidence")
    op.drop_table("pattern_evidence")

    op.drop_index(
        "ix_pattern_observations_run_id", table_name="pattern_observations"
    )
    op.drop_index(
        "ix_pattern_observations_hypothesis", table_name="pattern_observations"
    )
    op.drop_table("pattern_observations")

    op.drop_index(
        "ix_pattern_hypotheses_parent_id", table_name="pattern_hypotheses"
    )
    op.drop_index("ix_pattern_hypotheses_run_id", table_name="pattern_hypotheses")
    op.drop_index("ix_pattern_hypotheses_status", table_name="pattern_hypotheses")
    op.drop_index(
        "ix_pattern_hypotheses_key_version", table_name="pattern_hypotheses"
    )
    op.drop_table("pattern_hypotheses")

    op.drop_index("ix_pattern_runs_calculated_at", table_name="pattern_runs")
    op.drop_index("ix_pattern_runs_as_of", table_name="pattern_runs")
    op.drop_table("pattern_runs")
