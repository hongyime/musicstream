"""C3: pg_trgm GIN indexes for /library search (Alembic 0014)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COLUMNS = ("title", "artist", "album")


def _offline_sql(*args: str) -> str:
    env = {**os.environ, "DATABASE_URL": "postgresql://offline:offline@localhost:5432/offline",
           "SKIP_BACKGROUND_STARTUP": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args, "--sql"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return proc.stdout


@pytest.mark.parametrize("column", COLUMNS)
def test_0014_upgrade_creates_trigram_gin_index(column: str) -> None:
    sql = _offline_sql("upgrade", "0013:0014")
    assert "CREATE EXTENSION IF NOT EXISTS pg_trgm" in sql
    assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tracks_{column}_trgm" in sql
    assert f"USING gin ({column} gin_trgm_ops)" in sql


def test_0014_downgrade_drops_every_index_cleanly() -> None:
    sql = _offline_sql("downgrade", "0014:0013")
    for column in COLUMNS:
        assert f"DROP INDEX CONCURRENTLY IF EXISTS ix_tracks_{column}_trgm" in sql
    assert "CREATE" not in sql


def test_migration_smoke_runs_on_migration_changes() -> None:
    workflow = (ROOT / ".github/workflows/migration-smoke.yml").read_text()
    assert '"migrations/**"' in workflow
