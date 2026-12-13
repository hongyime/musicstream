"""Persist bounded ListenBrainz history sync and imported listens."""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "listenbrainz_history_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("cursor_max_ts", sa.BigInteger(), nullable=False),
        sa.Column("cutoff_ts", sa.BigInteger(), nullable=False),
        sa.Column("pages_processed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("events_imported", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.String(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_listenbrainz_history_sync_runs_status",
        "listenbrainz_history_sync_runs",
        ["status"],
    )
    op.create_table(
        "listenbrainz_history_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_event_key", sa.String(), nullable=False, unique=True),
        sa.Column("listened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "track_id",
            sa.Integer(),
            sa.ForeignKey("tracks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("recording_mbid", sa.String(), nullable=True),
        sa.Column("track_name", sa.String(), nullable=False),
        sa.Column("artist_name", sa.String(), nullable=False),
        sa.Column("release_name", sa.String(), nullable=True),
    )
    op.create_index(
        "idx_listenbrainz_history_listened_id",
        "listenbrainz_history_events",
        ["listened_at", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_listenbrainz_history_listened_id",
        table_name="listenbrainz_history_events",
    )
    op.drop_table("listenbrainz_history_events")
    op.drop_index(
        "ix_listenbrainz_history_sync_runs_status",
        table_name="listenbrainz_history_sync_runs",
    )
    op.drop_table("listenbrainz_history_sync_runs")
