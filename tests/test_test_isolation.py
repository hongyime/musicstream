"""P1: pytest must never write to the production ``logs/`` directory and
module-level rate-limiter singletons must not leak state between tests."""
import logging
import os
import subprocess
import sys
from pathlib import Path

from src import rate_limiter
from src.core import config

PROD_LOG_DIR = config.BASE_DIR / "logs"


def test_config_log_dir_is_isolated_under_pytest():
    assert Path(config.LOG_DIR).resolve() != PROD_LOG_DIR.resolve()


def test_daemon_and_tasks_log_dir_is_isolated_under_pytest():
    import src.daemon as daemon
    from src.core import tasks

    assert Path(daemon.LOG_DIR).resolve() != PROD_LOG_DIR.resolve()
    assert Path(tasks.LOG_DIR).resolve() != PROD_LOG_DIR.resolve()


def test_root_file_handlers_never_target_prod_logs():
    import src.daemon  # noqa: F401 — import configures root handlers

    prod = str(PROD_LOG_DIR.resolve())
    file_targets = [
        getattr(h, "baseFilename", "")
        for h in logging.getLogger().handlers
        if isinstance(h, logging.FileHandler)
    ]
    assert file_targets, "daemon import should attach file handlers"
    assert not any(t.startswith(prod) for t in file_targets), file_targets


def test_config_log_dir_honours_env_override(tmp_path):
    env = {**os.environ, "LOG_DIR": str(tmp_path / "custom")}
    out = subprocess.run(
        [sys.executable, "-c", "from src.core.config import LOG_DIR; print(LOG_DIR)"],
        cwd=config.BASE_DIR, env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == str(tmp_path / "custom")


def test_config_log_dir_defaults_to_repo_logs_without_env():
    env = {k: v for k, v in os.environ.items() if k != "LOG_DIR"}
    out = subprocess.run(
        [sys.executable, "-c", "from src.core.config import LOG_DIR; print(LOG_DIR)"],
        cwd=config.BASE_DIR, env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == str(PROD_LOG_DIR)


# The two tests below are order-dependent on purpose (pytest runs a module's
# tests in definition order): the first dirties the process-wide singleton,
# the second proves the autouse reset fixture discarded it.
def test_limiter_singleton_a_dirty_state():
    limiter = rate_limiter.get_adaptive_provider_limiter()
    limiter._musicstream_test_marker = True  # type: ignore[attr-defined]
    assert rate_limiter._adaptive_provider_limiter is limiter


def test_limiter_singleton_b_is_reset_between_tests():
    assert rate_limiter._adaptive_provider_limiter is None
    fresh = rate_limiter.get_adaptive_provider_limiter()
    assert not hasattr(fresh, "_musicstream_test_marker")


# ── P2: query_counter fixture ────────────────────────────────────────────────
def test_query_counter_records_sql_only_inside_context(engine, session, query_counter):
    from sqlalchemy import text

    session.execute(text("SELECT 1"))  # outside the context: not recorded
    with query_counter(engine) as queries:
        session.execute(text("SELECT count(*) FROM tracks"))
        session.execute(text("SELECT count(*) FROM sources"))
    session.execute(text("SELECT 2"))  # after exit: listener removed

    assert len(queries) == 2
    assert sum("FROM tracks" in q for q in queries) == 1
