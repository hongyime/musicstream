"""Persisted manual job records for cross-worker /jobs visibility (T2)."""
import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "manual_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("result_json", sa.String(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_unique_constraint("uq_manual_jobs_job_id", "manual_jobs", ["job_id"])
    op.create_index("ix_manual_jobs_job_id", "manual_jobs", ["job_id"])
    op.create_index("ix_manual_jobs_status", "manual_jobs", ["status"])


def downgrade() -> None:
    op.drop_table("manual_jobs")
