"""pg_trgm GIN indexes so /library ILIKE '%q%' search uses an index (C3).

Built CONCURRENTLY inside autocommit blocks: tracks holds ~1M rows and the
daemon writes to it continuously, so a plain CREATE INDEX would block writes
for the whole build. The pg_trgm extension is left in place on downgrade —
it is harmless and other objects may come to depend on it.
"""
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

_COLUMNS = ("title", "artist", "album")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    with op.get_context().autocommit_block():
        for column in _COLUMNS:
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tracks_{column}_trgm "
                f"ON tracks USING gin ({column} gin_trgm_ops)"
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for column in _COLUMNS:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS ix_tracks_{column}_trgm")
