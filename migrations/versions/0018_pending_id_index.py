"""Partial index for pending-track paging sweeps (T9).

download_pending/download_pending_librespot page by id over
status='pending' rows; idx_tracks_status (0001) forces a sort of the
whole pending set on every chunk. A partial index on id WHERE
status='pending' serves the ordered paging directly.
"""
import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_tracks_pending_id",
        "tracks",
        ["id"],
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_tracks_pending_id", table_name="tracks")
