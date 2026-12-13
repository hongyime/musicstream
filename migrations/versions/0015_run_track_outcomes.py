"""Attribute download attempts and outcomes to daemon runs."""
import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "download_attempts",
        sa.Column("daemon_run_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_download_attempts_daemon_run_id",
        "download_attempts",
        "daemon_runs",
        ["daemon_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "idx_download_attempts_daemon_run_id",
        "download_attempts",
        ["daemon_run_id"],
    )
    op.create_table(
        "run_track_outcomes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "daemon_run_id",
            sa.Integer(),
            sa.ForeignKey("daemon_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "track_id",
            sa.Integer(),
            sa.ForeignKey("tracks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("pipeline_outcome", sa.String(), nullable=True),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column(
            "completed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "daemon_run_id",
            "track_id",
            name="uq_run_track_outcomes_run_track",
        ),
    )
    op.create_index(
        "idx_run_track_outcomes_track_id",
        "run_track_outcomes",
        ["track_id"],
    )


def downgrade() -> None:
    op.drop_index("idx_run_track_outcomes_track_id", table_name="run_track_outcomes")
    op.drop_table("run_track_outcomes")
    op.drop_index("idx_download_attempts_daemon_run_id", table_name="download_attempts")
    op.drop_constraint(
        "fk_download_attempts_daemon_run_id",
        "download_attempts",
        type_="foreignkey",
    )
    op.drop_column("download_attempts", "daemon_run_id")
