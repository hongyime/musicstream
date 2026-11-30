"""P2.1 optional Postgres integration smoke via Testcontainers.

Skips cleanly when testcontainers/docker unavailable. CI can run with Docker.
"""
from __future__ import annotations

import os
import subprocess

import pytest

pytest.importorskip("testcontainers")

try:
    from testcontainers.postgres import PostgresContainer as PostgresContainer
except Exception:  # pragma: no cover - version compatibility
    from testcontainers.modules.postgres import PostgresContainer as PostgresContainer


def _docker_available() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


@pytest.mark.skipif(not _docker_available(), reason="docker not available")
def test_alembic_upgrade_head_on_postgres_container() -> None:
    with PostgresContainer("postgres:16") as pg:
        url = pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
        env = os.environ.copy()
        env["DATABASE_URL"] = url
        env["SKIP_BACKGROUND_STARTUP"] = "1"
        env["DAEMON_API_TOKEN"] = "test-token"
        result = subprocess.run(
            ["uv", "run", "--with-requirements", "requirements.txt", "alembic", "upgrade", "head"],
            cwd=os.getcwd(),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr
