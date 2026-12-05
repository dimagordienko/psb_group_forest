"""Add pipeline run and error logs."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.create_table(
        "pipeline_runs",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="running"),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("stage", sa.Text(), nullable=False, server_default="all"),
        sa.Column("rules_version", sa.Text()),
        sa.Column("model", sa.Text()),
        sa.Column("processed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("errors", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("collected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("filtered", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("events", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mapped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("validated", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("triggers", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("risk_signals", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notified", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stage_stats", sa.Text(), server_default="{}"),
    )
    op.create_table(
        "pipeline_errors",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column(
            "run_id",
            sa.Integer(),
            sa.ForeignKey("pipeline_runs.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("source", sa.Text()),
        sa.Column("error", sa.Text(), nullable=False),
    )
    op.create_index("ix_pipeline_runs_started_at", "pipeline_runs", ["started_at"])
    op.create_index(
        "ix_pipeline_errors_occurred_at", "pipeline_errors", ["occurred_at"]
    )


def downgrade():
    op.drop_index("ix_pipeline_errors_occurred_at", table_name="pipeline_errors")
    op.drop_index("ix_pipeline_runs_started_at", table_name="pipeline_runs")
    op.drop_table("pipeline_errors")
    op.drop_table("pipeline_runs")
