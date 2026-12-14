import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Optional, Callable, Any

from src.core.config import (
    LOG_DIR,
)

logger = logging.getLogger("musicstream.daemon")

# ── Resilience Helpers ────────────────────────────────────────────────────────


_SPOTIFY_TASK_LOCK = threading.Lock()


_DOWNLOAD_PIPELINE_LOCK = threading.Lock()
# DaemonRun ids of pipelines currently holding _DOWNLOAD_PIPELINE_LOCK; never
# closed as "interrupted" by _close_orphaned_runs().


_ACTIVE_RUN_IDS: set[int] = set()


_BACKUP_LOCK = threading.Lock()


_BACKUP_VERIFY_LOCK = threading.Lock()


_DOWNLOAD_ATTEMPT_PRUNE_LOCK = threading.Lock()


_AUDIO_DOWNLOAD_EXTENSIONS = frozenset({
    ".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".wma",
})


_QUARANTINED_AUDIO_RE = re.compile(
    r"\.(?:aac|flac|m4a|mp3|ogg|opus|wav|wma)\.orphan-\d+$", re.IGNORECASE,
)


_EXPECTED_RESTORE_TABLES = (
    "alembic_version",
    "daemon_runs",
    "download_attempts",
    "download_attempt_aggregates",
    "download_intents",
    "lb_recommendations",
    "sources",
    "track_sources",
    "tracks",
)


_PREMIUM_METHOD_PREFIXES = ("spotiflac_", "librespot")



def _spotify_task_min_token_hours() -> float:
    try:
        return max(0.0, float(os.environ.get("SPOTIFY_TASK_MIN_TOKEN_HOURS", "0.5")))
    except ValueError:
        return 0.5


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def stale_download_minutes() -> int:
    return _int_env("STALE_DOWNLOAD_MINUTES", 30, minimum=1)


def download_progress_max_stale_hours() -> float:
    try:
        return max(0.0, float(os.environ.get("DOWNLOAD_PROGRESS_MAX_STALE_HOURS", "6")))
    except ValueError:
        return 6.0


def download_progress_startup_grace_seconds() -> int:
    return _int_env("DOWNLOAD_PROGRESS_STARTUP_GRACE_S", 1800, minimum=0)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _run_spotify_task(task_name: str, work: Callable[[], Any]) -> Any:
    """Run one Spotify task at a time and refresh a stale cache first."""
    if not _SPOTIFY_TASK_LOCK.acquire(blocking=False):
        logger.warning("%s skipped: another Spotify task is already running.", task_name)
        return None
    try:
        from src.core.jobs.token import refresh_spotify_token_if_expired

        refresh_spotify_token_if_expired(max_age_hours=_spotify_task_min_token_hours())
        return work()
    finally:
        _SPOTIFY_TASK_LOCK.release()


def pause_on_no_internet(func: Callable) -> Callable:
    """Decorator that blocks execution until internet is available."""
    @wraps(func)
    def wrapper(*args, **kwargs) -> Any:
        from src.utils import wait_for_internet
        wait_for_internet()
        return func(*args, **kwargs)
    return wrapper

# ── Stats Helpers ─────────────────────────────────────────────────────────────


def _get_db_track_count() -> int:
    """Return the total number of tracks in the DB, or 0 on error."""
    try:
        from src.db import get_session
        from src.models import Track
        with get_session() as session:
            return session.query(Track).count()
    except Exception as exc:
        logger.warning("Could not query DB track count: %s", exc)
        return 0


def _get_last_daemon_run():
    """Return the most recent DaemonRun row, or None."""
    try:
        from src.db import get_session
        from src.models import DaemonRun
        with get_session() as session:
            return (
                session.query(DaemonRun)
                .order_by(DaemonRun.started_at.desc())
                .first()
            )
    except Exception as exc:
        logger.warning("Could not query last daemon run: %s", exc)
        return None


def _get_errors_log_size() -> float:
    """Return the size of errors.log in MB."""
    path = LOG_DIR / "errors.log"
    try:
        return path.stat().st_size / (1024 * 1024)
    except OSError:
        return 0.0

# ── Pipeline Tasks ────────────────────────────────────────────────────────────

@pause_on_no_internet


def _record_run_track_outcome(
    session,
    run_id: Optional[int],
    track_id: int,
    outcome: str,
    pipeline_outcome: Optional[str],
    error: Optional[str],
) -> None:
    if run_id is None:
        return

    from src.models import RunTrackOutcome

    row = session.query(RunTrackOutcome).filter_by(
        daemon_run_id=run_id,
        track_id=track_id,
    ).one_or_none()
    if row is None:
        row = RunTrackOutcome(
            daemon_run_id=run_id,
            track_id=track_id,
        )
        session.add(row)
    row.outcome = outcome
    row.pipeline_outcome = pipeline_outcome
    row.error = error
    row.completed_at = datetime.now(timezone.utc)
    session.flush()


def _refresh_run_outcome_counters(session, run_id: int) -> None:
    from sqlalchemy import func
    from src.models import DaemonRun, RunTrackOutcome

    run = session.get(DaemonRun, run_id)
    if run is None:
        logger.error("Cannot refresh outcomes for missing daemon run %d", run_id)
        return
    counts = dict(
        session.query(RunTrackOutcome.outcome, func.count(RunTrackOutcome.id))
        .filter(RunTrackOutcome.daemon_run_id == run_id)
        .group_by(RunTrackOutcome.outcome)
        .all()
    )
    run.tracks_downloaded = counts.get("succeeded", 0)
    run.tracks_failed = counts.get("failed", 0) + counts.get("interrupted", 0)


def _record_run_start(run_type: str) -> Optional[int]:
    try:
        from src.db import get_session
        from src.models import DaemonRun
        with get_session() as session:
            _close_orphaned_runs(session)
            run = DaemonRun(started_at=datetime.now(timezone.utc), run_type=run_type)
            session.add(run)
            session.flush()
            run_id = run.id
            session.commit() # Need to commit to see it in other sessions
        return run_id
    except Exception as exc:
        logger.warning("Could not record run start: %s", exc)
        return None


def _close_orphaned_runs(session, stale_after_seconds: int = 3600) -> int:
    """Mark daemon_runs with completed_at IS NULL and started_at older than
    ``stale_after_seconds`` as interrupted. Called at the start of every new run
    so observability counters stop drifting forever when the container is
    killed mid-pipeline.

    Returns the number of rows updated.
    """
    from src.models import DaemonRun
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
    now = datetime.now(timezone.utc)
    try:
        query = (
            session.query(DaemonRun)
            .filter(DaemonRun.completed_at.is_(None))
            .filter(DaemonRun.started_at < cutoff)
        )
        if _ACTIVE_RUN_IDS:
            query = query.filter(DaemonRun.id.notin_(list(_ACTIVE_RUN_IDS)))
        stale = query.all()
        for run in stale:
            run.completed_at = now
            run.notes = (run.notes + " | " if run.notes else "") + "interrupted"
            _refresh_run_outcome_counters(session, run.id)
        if stale:
            session.flush()
            logger.info("Closed %d orphaned daemon_runs as interrupted", len(stale))
        return len(stale)
    except Exception as exc:
        logger.warning("Orphaned-run cleanup failed: %s", exc)
        return 0


def _record_run_complete(run_id: Optional[int] = None, downloaded: int = 0, failed: int = 0, scraped: int = 0, requeued: int = 0, notes: Optional[str] = None) -> None:
    try:
        from src.db import get_session
        from src.models import DaemonRun
        with get_session() as session:
            if run_id is not None:
                run = session.get(DaemonRun, run_id)
            else:
                run = session.query(DaemonRun).order_by(DaemonRun.started_at.desc()).first()
            if run:
                run.completed_at = datetime.now(timezone.utc)
                _refresh_run_outcome_counters(session, run.id)
                downloaded = run.tracks_downloaded
                failed = run.tracks_failed
                run.tracks_scraped = scraped
                run.tracks_requeued = requeued
                if notes:
                    run.notes = notes
                session.commit()

                # §W3 T17/V12: run summary webhook (NOTIFY_ON=all only).
                try:
                    from src.services.notify import notify_run_summary
                    notify_run_summary(
                        run_type=run.run_type,
                        downloaded=downloaded, failed=failed,
                        scraped=scraped, requeued=requeued, notes=notes,
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.debug("run-summary webhook skipped: %s", exc)
    except Exception as exc:
        # Broad by design (T7 allowlist): run recording runs on every
        # pipeline exit path and must never mask the pipeline result.
        logger.warning("Could not record run completion: %s", exc)
