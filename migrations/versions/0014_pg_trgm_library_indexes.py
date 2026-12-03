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

_COLUMNS = ("title", "artist", "album")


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
        for column in _COLUMNS:
            if _invalid_index(f"ix_tracks_{column}_trgm"):
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS ix_tracks_{column}_trgm")
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tracks_{column}_trgm "
                f"ON tracks USING gin ({column} gin_trgm_ops)"
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for column in _COLUMNS:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS ix_tracks_{column}_trgm")
