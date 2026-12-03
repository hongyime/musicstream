"""pg_trgm GIN indexes so /library ILIKE '%q%' search uses an index (C3).

Built CONCURRENTLY inside autocommit blocks: tracks holds ~1M rows and the
daemon writes to it continuously, so a plain CREATE INDEX would block writes
for the whole build. The pg_trgm extension is left in place on downgrade —
it is harmless and other objects may come to depend on it.
"""
import sqlalchemy as sa
from alembic import context, op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

# Literal statements (no string formatting) per index: name -> (create, drop).
_INDEXES = {
    "ix_tracks_title_trgm": (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tracks_title_trgm ON tracks USING gin (title gin_trgm_ops)",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_tracks_title_trgm",
    ),
    "ix_tracks_artist_trgm": (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tracks_artist_trgm ON tracks USING gin (artist gin_trgm_ops)",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_tracks_artist_trgm",
    ),
    "ix_tracks_album_trgm": (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tracks_album_trgm ON tracks USING gin (album gin_trgm_ops)",
        "DROP INDEX CONCURRENTLY IF EXISTS ix_tracks_album_trgm",
    ),
}


def _invalid_index(name: str) -> bool:
    """A cancelled CONCURRENTLY build leaves an INVALID index that IF NOT EXISTS
    would silently keep; detect it so a re-run rebuilds it."""
    if context.is_offline_mode():
        return False
    return bool(op.get_bind().execute(sa.text(
        "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = :name AND NOT i.indisvalid"
    ), {"name": name}).first())


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    with op.get_context().autocommit_block():
        for name, (create_sql, drop_sql) in _INDEXES.items():
            if _invalid_index(name):
                op.execute(drop_sql)
            op.execute(create_sql)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for _create_sql, drop_sql in _INDEXES.values():
            op.execute(drop_sql)
