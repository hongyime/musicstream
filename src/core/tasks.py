import logging
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Optional, Callable, Any

from src.core.config import (
    LOG_DIR, BACKUP_DIR, BACKUP_RETENTION_DAYS, BACKUP_KEEP_COUNT, DISABLE_DOWNLOADS,
    DOWNLOAD_PIPELINE_MAX_SECONDS, DOWNLOAD_PIPELINE_MAX_TRACKS, MEDIA_DIR,
    DOWNLOAD_PROGRESS_STALE_CHECKS_REQUIRED, SPOTIFY_CLIENT_ID,
    SPOTIFY_HTTP_TIMEOUT_SECONDS,
)
from src.process_utils import run_with_timeout, terminate_process_tree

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


def cleanup_stale_temp_files(max_age_hours: int = 2) -> int:
    """Delete abandoned regular files from the private download work directory."""
    from src.ingestion.downloader import TEMP_DIR

    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    try:
        for path in Path(TEMP_DIR).iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError as exc:
                logger.warning("Could not remove stale temp file %s: %s", path, exc)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        logger.warning("Could not scan temp directory %s: %s", TEMP_DIR, exc)
        return 0
    if removed:
        logger.info("Removed %d stale temp file(s).", removed)
    return removed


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
def integrity_check() -> None:
    """Run the file integrity checker and log results."""
    logger.info("Running integrity check…")
    try:
        from src.db import get_session
        from src.integrity.checker import IntegrityChecker
        checker = IntegrityChecker()
        # Optional bound per run (resumes stalest-first next time); unset or
        # invalid = check everything, as before.
        try:
            max_tracks: Optional[int] = int(os.environ.get("INTEGRITY_MAX_TRACKS", ""))
        except ValueError:
            max_tracks = None
        if max_tracks is not None and max_tracks <= 0:
            max_tracks = None
        with get_session() as session:
            result = checker.run(session, max_tracks=max_tracks)
        logger.info(
            "Integrity check complete: total=%d ok=%d missing=%d corrupt=%d",
            result.total_checked, result.ok, result.missing, result.corrupt,
        )
    except Exception as exc:
        logger.error("Integrity check failed: %s", exc, exc_info=True)

@pause_on_no_internet
def spotify_incremental_sync() -> None:
    """Run Spotify incremental sync and log new track count."""
    logger.info("Running Spotify incremental sync.")
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.incremental_sync(session)

        new_tracks = _run_spotify_task("Spotify incremental sync", _work)
        if new_tracks is not None:
            logger.info("Spotify incremental sync complete: %d new tracks", new_tracks)
    except Exception as exc:
        logger.error("Spotify incremental sync failed: %s", exc, exc_info=True)


@pause_on_no_internet
def spotify_saved_albums_sync() -> None:
    """Pull every Spotify Saved Album and upsert all its tracks."""
    logger.info("Running Spotify saved-albums sync.")
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.saved_albums_sync(session)

        new_tracks = _run_spotify_task("Spotify saved-albums sync", _work)
        if new_tracks is not None:
            logger.info("Spotify saved-albums sync complete: %d new tracks", new_tracks)
    except Exception as exc:
        logger.error("Spotify saved-albums sync failed: %s", exc, exc_info=True)


@pause_on_no_internet
def spotify_followed_artists_sync() -> None:
    """Pull every followed artist's full discography (heavy weekly sweep)."""
    logger.info("Running Spotify followed-artists sync.")
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.followed_artists_sync(session)

        new_tracks = _run_spotify_task("Spotify followed-artists sync", _work)
        if new_tracks is not None:
            logger.info("Spotify followed-artists sync complete: %d new tracks", new_tracks)
    except Exception as exc:
        logger.error("Spotify followed-artists sync failed: %s", exc, exc_info=True)


@pause_on_no_internet
def spotify_liked_artists_expand(batch_size: int = 50) -> None:
    """LIKED_ARTISTS_EXPAND_V1: discography-expand artists from Liked Songs +
    Saved Albums, including appears_on (guest features). Bounded daily job —
    chips away at the long tail without bursting the Spotify rate limiter."""
    logger.info("Running Spotify liked-artists expand (batch=%d).", batch_size)
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.liked_artists_expand(session, batch_size=batch_size)

        result = _run_spotify_task("Spotify liked-artists expand", _work)
        if result is not None:
            logger.info(
                "Spotify liked-artists expand complete: %d artists, %d new tracks, %d remaining",
                result.get("artists_expanded", 0),
                result.get("new_tracks", 0),
                result.get("remaining", 0),
            )
    except Exception as exc:
        logger.error("Spotify liked-artists expand failed: %s", exc, exc_info=True)


@pause_on_no_internet
def maybe_run_full_backfill() -> int:
    """One-time catch-up: if the DB has no album/artist sources yet, run a full
    backfill so saved-albums and followed-artists data lands. Idempotent — once
    the sources exist, this is a no-op on every subsequent boot.

    Returns the number of new tracks ingested (0 if skipped).
    """
    try:
        from src.db import get_session
        from src.models import Source, SourceType

        with get_session() as session:
            existing = (
                session.query(Source)
                .filter(Source.source_type.in_([SourceType.ALBUM.value, SourceType.ARTIST.value]))
                .count()
            )
        if existing > 0:
            logger.info("Full backfill skip: %d album/artist sources already exist", existing)
            return 0

        logger.info("Full backfill: no album/artist sources yet — running one-time catch-up")

        def _work():
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.full_backfill(session)

        new_tracks = _run_spotify_task("Spotify full backfill", _work)
        if new_tracks is None:
            return 0
        logger.info("Full backfill complete: %d new tracks", new_tracks)
        return new_tracks
    except Exception as exc:
        logger.error("Full backfill failed (non-fatal): %s", exc, exc_info=True)
        return 0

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


def reset_orphaned_downloads(all_rows: bool = False, stale_after_minutes: int = 30) -> int:
    """Reset stranded status='downloading' rows back to 'pending'. (P0-1)

    Rows strand in DOWNLOADING when the process dies mid-sweep: phase 1
    (librespot) of download_pipeline() claims rows outside the
    Phase-2 reset in DownloadOrchestrator.download_pending(), so a hard restart
    leaks queue slots permanently.

    all_rows=True  - reset EVERY downloading row (boot path). Safe because
                     --workers 1 guarantees no download worker survives a
                     process restart, so nothing is genuinely in flight.
    all_rows=False - only reset rows whose updated_at is older than
                     ``stale_after_minutes`` (mid-run path). A scheduled run
                     overlapping a still-running pipeline must not yank rows
                     from under live workers, which bump updated_at on every
                     tier transition, so an old timestamp is provably crashed.

    Returns the number of rows reset.
    """
    from datetime import timedelta
    from sqlalchemy import or_
    from src.db import get_session
    from src.models import Track, TrackStatus
    try:
        with get_session() as session:
            q = session.query(Track).filter(Track.status == TrackStatus.DOWNLOADING.value)
            if not all_rows:
                cutoff = datetime.now(timezone.utc) - timedelta(minutes=stale_after_minutes)
                q = q.filter(
                    or_(
                        Track.heartbeat_at < cutoff,
                        (Track.heartbeat_at.is_(None)) & (Track.updated_at < cutoff),
                    )
                )
            stale_tracks = q.all()
            affected_run_ids: set[int] = set()
            for track in stale_tracks:
                run_id = track.daemon_run_id
                if run_id is not None:
                    _record_run_track_outcome(
                        session,
                        run_id,
                        track.id,
                        "interrupted",
                        "interrupted",
                        "download claim expired before a pipeline outcome was recorded",
                    )
                    affected_run_ids.add(run_id)
                track.status = TrackStatus.PENDING.value
                track.claimed_at = None
                track.heartbeat_at = None
                track.claim_owner = None
                track.daemon_run_id = None
            for run_id in affected_run_ids:
                _refresh_run_outcome_counters(session, run_id)
            count = len(stale_tracks)
            session.commit()
        if count:
            logger.info(
                "reset_orphaned_downloads: %d stranded DOWNLOADING row(s) -> PENDING (all_rows=%s)",
                count, all_rows,
            )
        return count
    except Exception as exc:
        logger.error("reset_orphaned_downloads failed: %s", exc, exc_info=True)
        return 0


def requeue_stale_downloads(stale_after_minutes: Optional[int] = None) -> int:
    """Runtime watchdog for stuck DOWNLOADING rows.

    Unlike the boot-time all-row reset, this only requeues rows whose heartbeat
    or updated_at timestamp has gone stale, so an active worker keeps its claim.
    """
    minutes = stale_after_minutes if stale_after_minutes is not None else stale_download_minutes()
    count = reset_orphaned_downloads(all_rows=False, stale_after_minutes=minutes)
    if count:
        logger.warning("Stale download watchdog requeued %d stuck track(s).", count)
        try:
            from src.services.notify import notify_failure
            notify_failure(
                "Stale downloads requeued",
                detail=f"{count} downloading track(s) had no heartbeat for {minutes}+ minutes.",
            )
        except Exception as exc:
            logger.debug("stale-download webhook skipped: %s", exc)
    return count


def reconcile_download_intents() -> int:
    """Finalize complete interrupted moves, or requeue them without deleting candidates."""
    import shutil
    from src.db import get_session
    from src.models import DownloadIntent, Track, TrackStatus
    from src.utils import compute_sha256

    recovered = 0
    with get_session() as session:
        for intent in session.query(DownloadIntent).all():
            track = session.get(Track, intent.track_id)
            if track is None:
                # Ownerless intent: nothing to finalize or requeue. Leave any
                # candidate files where they are (never delete them) and drop
                # the intent so later intents still reconcile.
                logger.warning(
                    "Dropping download intent for missing track %s (target %s)",
                    intent.track_id, intent.target_path,
                )
                session.delete(intent)
                continue
            candidate = Path(intent.target_path)
            if candidate.is_file() and compute_sha256(str(candidate)) == intent.expected_sha256:
                track.file_path = intent.target_path
                track.file_sha256 = intent.expected_sha256
                track.file_size_bytes = candidate.stat().st_size
                track.format = intent.format
                track.status = TrackStatus.DOWNLOADED.value
                recovered += 1
            else:
                # Retain partial or staged files as recovery candidates.
                for path in (candidate, Path(intent.staged_path)):
                    if path.is_file():
                        quarantine = path.with_name(f"{path.name}.orphan-{int(time.time())}")
                        suffix = 1
                        while quarantine.exists():
                            quarantine = path.with_name(f"{path.name}.orphan-{int(time.time())}-{suffix}")
                            suffix += 1
                        shutil.move(str(path), str(quarantine), copy_function=shutil.copyfile)
                track.status = TrackStatus.PENDING.value
                track.file_path = track.file_sha256 = track.file_size_bytes = None
                track.claimed_at = track.heartbeat_at = track.claim_owner = track.daemon_run_id = None
            session.delete(intent)
    return recovered


def get_download_liveness(
    *,
    stale_after_minutes: Optional[int] = None,
    max_stale_hours: Optional[float] = None,
    startup_grace_seconds: Optional[int] = None,
    daemon_uptime_seconds: Optional[float] = None,
) -> dict:
    """Return download progress liveness from PostgreSQL state.

    Degraded means: downloads are enabled, there is pending work, the daemon is
    past its startup grace period, and no successful download has happened
    inside the configured freshness window. Stale DOWNLOADING claims are also
    reported independently so callers can requeue or restart.
    """
    from datetime import timedelta
    from sqlalchemy import func, or_
    from src.db import get_session
    from src.models import DownloadAttempt, Track, TrackStatus

    minutes = stale_after_minutes if stale_after_minutes is not None else stale_download_minutes()
    hours = max_stale_hours if max_stale_hours is not None else download_progress_max_stale_hours()
    grace = (
        startup_grace_seconds
        if startup_grace_seconds is not None
        else download_progress_startup_grace_seconds()
    )
    uptime = daemon_uptime_seconds if daemon_uptime_seconds is not None else grace + 1

    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(minutes=minutes)
    success_cutoff = now - timedelta(hours=hours)

    with get_session() as session:
        pending = session.query(func.count()).select_from(Track).filter(
            Track.status == TrackStatus.PENDING.value
        ).scalar() or 0
        eligible_pending = session.query(func.count()).select_from(Track).filter(
            Track.status == TrackStatus.PENDING.value,
            Track.blocked.is_(False),
            or_(Track.next_retry_at.is_(None), Track.next_retry_at <= now),
        ).scalar() or 0
        downloading = session.query(func.count()).select_from(Track).filter(
            Track.status == TrackStatus.DOWNLOADING.value
        ).scalar() or 0
        stale_downloading = session.query(func.count()).select_from(Track).filter(
            Track.status == TrackStatus.DOWNLOADING.value,
            or_(
                Track.heartbeat_at < stale_cutoff,
                (Track.heartbeat_at.is_(None)) & (Track.updated_at < stale_cutoff),
            ),
        ).scalar() or 0
        success_1h = session.query(func.count(DownloadAttempt.id)).filter(
            DownloadAttempt.success.is_(True),
            DownloadAttempt.method != "pipeline_pass",
            DownloadAttempt.attempted_at > now - timedelta(hours=1),
        ).scalar() or 0
        success_24h = session.query(func.count(DownloadAttempt.id)).filter(
            DownloadAttempt.success.is_(True),
            DownloadAttempt.method != "pipeline_pass",
            DownloadAttempt.attempted_at > now - timedelta(hours=24),
        ).scalar() or 0
        last_success_at = session.query(func.max(DownloadAttempt.attempted_at)).filter(
            DownloadAttempt.success.is_(True),
            DownloadAttempt.method != "pipeline_pass",
        ).scalar()

    last_success_at = _as_utc(last_success_at)
    last_success_age_seconds = None
    if last_success_at is not None:
        last_success_age_seconds = max(0, int((now - last_success_at).total_seconds()))

    past_startup_grace = uptime >= grace
    progress_fresh = True
    if not DISABLE_DOWNLOADS and eligible_pending > 0 and past_startup_grace:
        progress_fresh = last_success_at is not None and last_success_at >= success_cutoff

    return {
        "downloads_disabled": bool(DISABLE_DOWNLOADS),
        "pending": int(pending),
        "eligible_pending": int(eligible_pending),
        "downloading": int(downloading),
        "stale_downloading": int(stale_downloading),
        "stale_download_minutes": int(minutes),
        "success_1h": int(success_1h),
        "success_24h": int(success_24h),
        "last_success_at": last_success_at.isoformat() if last_success_at else None,
        "last_success_age_seconds": last_success_age_seconds,
        "progress_fresh": bool(progress_fresh),
        "progress_max_stale_hours": float(hours),
        "startup_grace_seconds": int(grace),
        "past_startup_grace": bool(past_startup_grace),
    }


def _download_progress_alert_state_path() -> Path:
    return Path(os.environ.get(
        "DOWNLOAD_PROGRESS_ALERT_STATE_PATH",
        str(LOG_DIR / "download_progress_alert_state.json"),
    ))


def _read_download_progress_alert_state() -> dict:
    import json

    path = _download_progress_alert_state_path()
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Could not read download progress alert state %s: %s", path, exc)
        return {}
    return state if isinstance(state, dict) else {}


def _write_download_progress_alert_state(state: dict) -> None:
    import json
    import tempfile

    path = _download_progress_alert_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as state_file:
            json.dump(state, state_file, sort_keys=True)
        os.replace(tmp_path, path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def monitor_download_progress(*, daemon_uptime_seconds: float) -> None:
    """Alert once per sustained no-progress episode with eligible queued work."""
    try:
        liveness = get_download_liveness(daemon_uptime_seconds=daemon_uptime_seconds)
    except Exception as exc:
        logger.warning("Download progress monitor could not read liveness: %s", exc)
        return

    state = _read_download_progress_alert_state()
    eligible = (
        not liveness.get("downloads_disabled", True)
        and int(liveness.get("eligible_pending", 0)) > 0
        and liveness.get("past_startup_grace", False)
    )
    stale = eligible and not liveness.get("progress_fresh", True)
    if not stale:
        if state.get("stale_checks") or state.get("alerted"):
            state.update({
                "stale_checks": 0,
                "alerted": False,
                "resolved_at": datetime.now(timezone.utc).isoformat(),
            })
            try:
                _write_download_progress_alert_state(state)
            except OSError as exc:
                logger.warning("Could not reset download progress alert state: %s", exc)
        return

    try:
        stale_checks = max(0, int(state.get("stale_checks", 0))) + 1
    except (TypeError, ValueError):
        stale_checks = 1
    state["stale_checks"] = stale_checks
    if stale_checks >= DOWNLOAD_PROGRESS_STALE_CHECKS_REQUIRED and not state.get("alerted"):
        detail = (
            f"{liveness.get('eligible_pending')} eligible pending "
            f"({liveness.get('pending')} total pending); "
            f"last successful download age={liveness.get('last_success_age_seconds')}s; "
            f"stale checks={stale_checks}"
        )
        try:
            from src.services.notify import notify_failure
            notify_failure("Download progress stalled", detail=detail)
        except Exception as exc:
            logger.warning("Download progress webhook skipped: %s", exc)
        logger.warning("[DOWNLOAD_PROGRESS_STALE] %s", detail)
        state["alerted"] = True
    try:
        _write_download_progress_alert_state(state)
    except OSError as exc:
        logger.warning("Could not persist download progress alert state: %s", exc)


def reset_failed_tracks(session) -> int:
    """Requeue failed / failed_validation / timed_out tracks to PENDING for a
    fresh download cycle (POST /tracks/reset-failed).

    CRITICAL: also clears attempt_count + last_attempt_at. A track only reaches
    'failed' by hitting _GIVE_UP_THRESHOLD, so resetting status alone lets
    _should_give_up() re-fail it on the first tier miss without a real retry —
    defeating the entire point of the reset. Caller owns the transaction.
    """
    from src.models import Track, TrackStatus
    return (
        session.query(Track)
        .filter(Track.status.in_(["failed", "failed_validation", "timed_out"]))
        .filter(Track.blocked.is_(False))  # §W3 V7: blocked tracks are inert
        .update(
            {
                "status": TrackStatus.PENDING.value,
                "attempt_count": 0,
                "last_attempt_at": None,
                "content_failure_passes": 0,
                "transient_failure_passes": 0,
                "consecutive_failed_passes": 0,
                "next_retry_at": None,
                "last_pipeline_outcome": None,
                "last_pipeline_error": None,
                "last_pipeline_pass_at": None,
                "claimed_at": None,
                "heartbeat_at": None,
                "claim_owner": None,
                "daemon_run_id": None,
            },
            synchronize_session=False,
        )
    )


def block_track(session, track_id: int, reason: str | None = None) -> bool:
    """Manually quarantine a track (§W3 T13/V7). Idempotent."""
    from src.models import Track
    track = session.get(Track, track_id)
    if track is None:
        return False
    track.blocked = True
    track.blocked_reason = reason or "manual"
    track.blocked_at = datetime.now(timezone.utc)
    session.flush()
    return True


def unblock_track(session, track_id: int) -> bool:
    """Release a quarantined track back into the pipeline (§W3 T13/V7).

    Gives the track a fresh start: status -> PENDING and download accounting
    cleared, mirroring reset_failed_tracks semantics for a single row.
    """
    from src.models import Track, TrackStatus
    track = session.get(Track, track_id)
    if track is None:
        return False
    track.blocked = False
    track.blocked_reason = None
    track.blocked_at = None
    track.status = TrackStatus.PENDING.value
    track.attempt_count = 0
    track.last_attempt_at = None
    track.content_failure_passes = 0
    track.transient_failure_passes = 0
    track.consecutive_failed_passes = 0
    track.next_retry_at = None
    track.last_pipeline_outcome = None
    track.last_pipeline_error = None
    track.last_pipeline_pass_at = None
    track.claimed_at = None
    track.heartbeat_at = None
    track.claim_owner = None
    track.daemon_run_id = None
    session.flush()
    return True


def auto_block_if_exhausted(session, track) -> bool:
    """Quarantine after AUTO_BLOCK_THRESHOLD consecutive complete content misses.

    The counter is maintained on Track once per pipeline outcome, so tier
    attempts, calendar boundaries, and retention pruning do not affect it.
    Provider-only transient failures are inconclusive and never trigger a block.
    """
    from src.core import config
    from src.models import TrackStatus

    if track.blocked or track.status == TrackStatus.DOWNLOADED.value:
        return False

    threshold = max(1, config.AUTO_BLOCK_THRESHOLD)
    failed_passes = track.consecutive_failed_passes or 0
    if track.last_pipeline_outcome != "content_miss" or failed_passes < threshold:
        return False

    track.blocked = True
    track.blocked_reason = f"auto: {failed_passes} consecutive content-miss pipeline passes"
    track.blocked_at = datetime.now(timezone.utc)
    session.flush()
    logger.warning(
        "[AUTO_BLOCK] track id=%d '%s' by '%s' — %d consecutive failed pipeline passes >= threshold %d",
        track.id, track.title, track.artist, failed_passes, threshold,
    )
    try:
        from src.services.notify import notify_failure
        notify_failure(
            f"Track auto-blocked after {failed_passes} failed passes",
            detail=f"{track.title} — {track.artist} (id={track.id})",
        )
    except Exception as exc:
        logger.debug("auto-block webhook skipped: %s", exc)
    return True


def _log_burn_rate() -> None:
    """P2-7: log throughput + ETA once per pipeline cycle. downloads/hr from
    successful attempts in the trailing hour, pending backlog, projected days.
    Surfaces whether the queue is converging (also exposed at /api/musicstream/burn-rate)."""
    try:
        from datetime import timedelta
        from src.db import get_session
        from src.models import Track, DownloadAttempt
        from sqlalchemy import func
        with get_session() as session:
            pending = session.query(Track).filter(Track.status == "pending").count()
            dl_1h = session.query(func.count(DownloadAttempt.id)).filter(
                DownloadAttempt.success.is_(True),
                DownloadAttempt.method != "pipeline_pass",
                DownloadAttempt.attempted_at > datetime.now(timezone.utc) - timedelta(hours=1),
            ).scalar() or 0
        if dl_1h > 0:
            logger.info(
                "Burn-rate: %d downloads/hr | %d pending | ETA ~%.1f days at current rate",
                dl_1h, pending, pending / dl_1h / 24.0,
            )
        else:
            logger.info("Burn-rate: 0 downloads in last hour | %d pending | ETA n/a", pending)
    except Exception as exc:
        logger.warning("Burn-rate logging failed: %s", exc)


def download_pipeline(
    run_id: Optional[int] = None, *, run_type: Optional[str] = None,
) -> tuple[int, int]:
    """Run one bounded download pass. Returns (downloaded, failed).

    With ``run_type`` (and no ``run_id``) the pipeline records its own
    DaemonRun — but only AFTER winning the lock, so an overlapping trigger
    neither creates a phantom run nor closes the live one as interrupted.
    """
    # Startup runs outside APScheduler's per-job max_instances protection.
    if not _DOWNLOAD_PIPELINE_LOCK.acquire(blocking=False):
        logger.info("Download pipeline skipped: another pipeline is already running.")
        return 0, 0
    deadline = time.monotonic() + DOWNLOAD_PIPELINE_MAX_SECONDS
    max_tracks = DOWNLOAD_PIPELINE_MAX_TRACKS
    owns_run = run_id is None and run_type is not None
    try:
        if owns_run and run_type is not None:
            run_id = _record_run_start(run_type)
        if run_id is not None:
            _ACTIVE_RUN_IDS.add(run_id)
        downloaded, failed = _run_download_pipeline(
            run_id, deadline=deadline, max_tracks=max_tracks,
        )
        if owns_run:
            _record_run_complete(run_id=run_id, downloaded=downloaded, failed=failed)
        return downloaded, failed
    finally:
        if run_id is not None:
            _ACTIVE_RUN_IDS.discard(run_id)
        _DOWNLOAD_PIPELINE_LOCK.release()


def _run_download_pipeline(
    run_id: Optional[int],
    *,
    deadline: float | None = None,
    max_tracks: int = 0,
) -> tuple[int, int]:
    """Pipeline body; caller holds _DOWNLOAD_PIPELINE_LOCK."""
    try:
        logger.info("Running download pipeline…")
        # P0-1 (defense-in-depth): clear rows stranded in DOWNLOADING by a
        # crashed prior run before claiming new work. 30-min cutoff
        # (all_rows=False) so a scheduled run overlapping a still-running
        # pipeline cannot reset rows held by live workers; the authoritative
        # all-rows reset runs once per boot in daemon._background_startup().
        reset_orphaned_downloads(all_rows=False)
        from src.db import get_session
        from src.ingestion.downloader import DownloadOrchestrator
        orchestrator = DownloadOrchestrator(daemon_run_id=run_id)

        def _remaining_seconds() -> float:
            if deadline is None:
                return float("inf")
            return max(0.0, deadline - time.monotonic())

        def _librespot_phase(
            max_seconds: float, phase_max_tracks: int,
        ) -> tuple[int, int]:
            try:
                with get_session() as session:
                    return orchestrator.download_pending_librespot(
                        session,
                        max_seconds=max_seconds,
                        deadline=deadline,
                        max_tracks=phase_max_tracks,
                    )
            except Exception as exc:  # noqa: BLE001 — non-fatal; batch continues
                logger.error("librespot sweep failed (non-fatal): %s", exc, exc_info=True)
                return 0, 0

        try:
            librespot_max_seconds = float(
                os.environ.get("LIBRESPOT_SWEEP_MAX_SECONDS", "7200"),
            )
        except ValueError:
            librespot_max_seconds = 7200.0
        if librespot_max_seconds <= 0:
            librespot_max_seconds = 7200.0

        def _librespot_budget() -> float:
            return min(librespot_max_seconds, _remaining_seconds())

        lib_dl = 0
        lib_fail = 0
        concurrent_sweep = os.environ.get(
            "LIBRESPOT_SWEEP_CONCURRENT", "false",
        ).lower() in ("1", "true", "yes", "on")
        if concurrent_sweep and not max_tracks:
            # Escape hatch for controlled experiments. Default stays serial so
            # streaming workers never overlap with the pooled downloader.
            import concurrent.futures as _cf

            budget = _librespot_budget()
            with _cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="librespot-sweep") as _lib_ex:
                _lib_future = _lib_ex.submit(_librespot_phase, budget, 0)
                try:
                    with get_session() as session:
                        downloaded, failed = orchestrator.download_pending(
                            session, deadline=deadline,
                        )
                except Exception as exc:  # noqa: BLE001 — non-fatal; one bad batch != dead cycle
                    logger.error("batch sweep failed (non-fatal): %s", exc, exc_info=True)
                    downloaded, failed = 0, 0
                lib_dl, lib_fail = _lib_future.result()
        else:
            remaining_tracks = (
                max(0, max_tracks) if max_tracks else 0
            )
            budget = _librespot_budget()
            if budget > 0 and (not max_tracks or remaining_tracks > 0):
                lib_dl, lib_fail = _librespot_phase(budget, remaining_tracks)
            else:
                logger.info("Skipping librespot phase: pipeline budget is exhausted.")

            remaining_tracks = (
                max(0, max_tracks - lib_dl - lib_fail) if max_tracks else 0
            )
            if _remaining_seconds() > 0 and (not max_tracks or remaining_tracks > 0):
                try:
                    with get_session() as session:
                        downloaded, failed = orchestrator.download_pending(
                            session,
                            deadline=deadline,
                            max_tracks=remaining_tracks,
                        )
                except Exception as exc:  # noqa: BLE001 — non-fatal; one bad batch != dead cycle
                    logger.error("batch sweep failed (non-fatal): %s", exc, exc_info=True)
                    downloaded, failed = 0, 0
            else:
                downloaded, failed = 0, 0
                logger.info("Skipping pooled phase: pipeline budget is exhausted.")
        logger.info(
            "Download pipeline phase complete: batch=%d librespot=%d failed=%d",
            downloaded, lib_dl, failed + lib_fail,
        )
        downloaded += lib_dl
        failed += lib_fail

        _log_burn_rate()
        return downloaded, failed
    except Exception as exc:
        logger.error("Download pipeline failed: %s", exc, exc_info=True)
        return 0, 0

def listenbrainz_discovery() -> None:
    """Run ListenBrainz discovery and export the m3u portable playlist."""
    logger.info("Running ListenBrainz discovery.")
    try:
        from src.db import get_session
        from src.discovery.listenbrainz import ListenBrainzDiscovery
        discovery = ListenBrainzDiscovery()
        with get_session() as session:
            new_tracks = discovery.run(session)
        logger.info("ListenBrainz discovery complete: %d new tracks", new_tracks)

        if new_tracks > 0 and os.environ.get("LB_ARTIST_EXPANSION", "true").lower() in ("1", "true", "yes", "on"):
            try:
                _expand_lb_track_artists()
            except Exception as exc:
                logger.warning("LB artist-discography expansion failed (non-fatal): %s", exc)

        # §W3 T15/V8: export portable .m3u playlist of newly discovered tracks.
        with get_session() as session:
            try:
                from src.discovery.m3u_export import export_weekly_discovery
                out_path = export_weekly_discovery(session)
                if out_path:
                    logger.info("Weekly discovery m3u exported: %s", out_path)
            except Exception as exc:
                logger.warning("m3u weekly export failed (non-fatal, V8): %s", exc)
    except Exception as exc:
        logger.error("ListenBrainz discovery failed: %s", exc, exc_info=True)


def orphan_file_inventory(
    media_dir: str | os.PathLike[str] | None = None,
    *,
    sample_limit: int = 25,
) -> dict[str, Any]:
    """Report media files without a DB owner and DB paths whose files are missing.

    This routine is read-only. It scans only audio files and the timestamped
    ``.orphan-<unix timestamp>`` files created by the organiser. A missing or
    unavailable media root is an error rather than an empty inventory, which
    avoids reporting every downloaded row as missing when the media mount is down.
    """
    from src.db import get_session
    from src.models import Track

    root = Path(media_dir) if media_dir is not None else Path(MEDIA_DIR)
    if not root.is_dir():
        raise FileNotFoundError(f"Media root is unavailable: {root}")

    sample_limit = max(0, int(sample_limit))

    def path_key(value: str | os.PathLike[str]) -> str:
        return os.path.normcase(os.path.abspath(os.fspath(value)))

    referenced_paths: set[str] = set()
    missing_file_count = 0
    missing_file_samples: list[dict[str, Any]] = []
    with get_session() as session:
        rows = (
            session.query(Track.id, Track.status, Track.file_path)
            .filter(Track.file_path.isnot(None), Track.file_path != "")
            .order_by(Track.id)
            .yield_per(500)
        )
        for track_id, status, stored_path in rows:
            stored_path = str(stored_path)
            referenced_paths.add(path_key(stored_path))
            if not Path(stored_path).is_file():
                missing_file_count += 1
                if len(missing_file_samples) < sample_limit:
                    missing_file_samples.append({
                        "track_id": track_id,
                        "status": status,
                        "file_path": stored_path,
                    })

    orphan_file_count = 0
    orphan_file_samples: list[str] = []
    scan_error_count = 0
    scan_error_samples: list[str] = []

    def record_scan_error(error: OSError) -> None:
        nonlocal scan_error_count
        scan_error_count += 1
        if len(scan_error_samples) < sample_limit:
            scan_error_samples.append(str(error))

    for directory, subdirectories, filenames in os.walk(
        root, followlinks=False, onerror=record_scan_error,
    ):
        subdirectories[:] = [
            name for name in subdirectories
            if not (Path(directory) / name).is_symlink()
        ]
        for filename in filenames:
            path = Path(directory) / filename
            if not path.is_file():
                continue
            lower_name = filename.lower()
            if path.suffix.lower() not in _AUDIO_DOWNLOAD_EXTENSIONS and not _QUARANTINED_AUDIO_RE.search(lower_name):
                continue
            if path_key(path) in referenced_paths:
                continue
            orphan_file_count += 1
            if len(orphan_file_samples) < sample_limit:
                orphan_file_samples.append(str(path))

    return {
        "media_root": str(root),
        "orphan_file_count": orphan_file_count,
        "orphan_file_samples": orphan_file_samples,
        "missing_file_count": missing_file_count,
        "missing_file_samples": missing_file_samples,
        "scan_error_count": scan_error_count,
        "scan_error_samples": scan_error_samples,
    }


def log_orphan_file_inventory() -> dict[str, Any] | None:
    """Run and log a read-only orphan inventory for the scheduler."""
    try:
        inventory = orphan_file_inventory()
    except Exception as exc:
        logger.warning("Orphan file inventory failed: %s", exc, exc_info=True)
        return None

    logger.info(
        "Orphan file inventory (dry-run): orphan_files=%d missing_files=%d "
        "scan_errors=%d orphan_samples=%s missing_samples=%s",
        inventory["orphan_file_count"],
        inventory["missing_file_count"],
        inventory["scan_error_count"],
        inventory["orphan_file_samples"],
        inventory["missing_file_samples"],
    )
    return inventory


def _invalid_metadata_filter(Track):
    """Return the shared definition of metadata that needs Spotify repair."""
    from sqlalchemy import func, or_

    return or_(
        Track.artist.is_(None), func.trim(Track.artist) == "",
        Track.album.is_(None), func.trim(Track.album) == "",
    )


def _spotify_metadata_client():
    """Create the metadata client from environment credentials only."""
    client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise RuntimeError("SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET are required")

    import spotipy
    from spotipy.oauth2 import SpotifyClientCredentials

    return spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
        ),
        requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
    )


def validate_invalid_tracks() -> dict[str, int]:
    """Repair empty artist/album metadata, or mark confirmed Spotify misses."""
    from src.db import get_session
    from src.models import Track, TrackStatus

    summary = {"checked": 0, "updated": 0, "marked_not_found": 0, "errors": 0}
    with get_session() as session:
        tracks = session.query(Track).filter(_invalid_metadata_filter(Track)).all()
        if not tracks:
            return summary
        try:
            spotify = _spotify_metadata_client()
        except Exception as exc:
            logger.warning("Invalid-track validation unavailable: %s", exc)
            summary["errors"] = len(tracks)
            return summary
        for track in tracks:
            summary["checked"] += 1
            spotify_id = track.spotify_id or track.spotify_uri.rsplit(":", 1)[-1]
            if not spotify_id:
                summary["errors"] += 1
                continue
            try:
                metadata = spotify.track(spotify_id)
            except Exception as exc:  # A 404 is the only confirmed unavailable result.
                if getattr(exc, "http_status", None) == 404:
                    track.status = TrackStatus.MISSING.value
                    summary["marked_not_found"] += 1
                else:
                    logger.warning("Spotify metadata lookup failed for track %d: %s", track.id, exc)
                    summary["errors"] += 1
                continue

            if not metadata:
                summary["errors"] += 1
                continue
            artists = metadata.get("artists") or []
            artist = ", ".join(item.get("name", "") for item in artists if item.get("name"))
            album = metadata.get("album") or {}
            album_name = album.get("name") or ""
            if artist:
                track.artist = artist
            if album_name:
                track.album = album_name
            if album.get("id"):
                track.spotify_album_id = album["id"]
            images = album.get("images") or []
            if images and images[0].get("url"):
                track.cover_art_url = images[0]["url"]
            if (track.artist or "").strip() and (track.album or "").strip():
                summary["updated"] += 1
            else:
                summary["errors"] += 1
    return summary


def _is_managed_path(path: str | os.PathLike[str], root: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _managed_regular_file(path: str | os.PathLike[str], root: Path) -> bool:
    """True only for a non-symlink regular file physically below ``root``."""
    try:
        candidate = Path(path)
        if not _is_managed_path(candidate, root):
            return False
        return stat.S_ISREG(candidate.lstat().st_mode)
    except (OSError, ValueError):
        return False


def _managed_audio_file(path: str | os.PathLike[str], root: Path) -> bool:
    return Path(path).suffix.lower() in _AUDIO_DOWNLOAD_EXTENSIONS and _managed_regular_file(path, root)


def cleanup_invalid_tracks(*, dry_run: bool = True) -> dict[str, Any]:
    """Remove validation-marked invalid rows and only their managed media files."""
    from src.db import get_session
    from src.models import Track, TrackStatus

    root = Path(MEDIA_DIR)
    result: dict[str, Any] = {
        "dry_run": dry_run, "deleted": 0, "requeued": 0, "skipped": 0,
        "errors": 0, "preserved_outside_media": [],
    }
    with get_session() as session:
        tracks = session.query(Track).filter(
            Track.status == TrackStatus.MISSING.value,
            _invalid_metadata_filter(Track),
        ).all()
        for track in tracks:
            path = track.file_path
            managed_file = bool(path and _managed_audio_file(path, root))
            if path and not _is_managed_path(path, root):
                result["skipped"] += 1
                result["preserved_outside_media"].append(path)
            if dry_run:
                result["deleted"] += 1
                continue
            try:
                if managed_file and path:
                    Path(path).unlink()
                session.delete(track)
                result["deleted"] += 1
            except OSError as exc:
                logger.warning("Could not remove invalid track %d file %s: %s", track.id, path, exc)
                result["errors"] += 1
    return result


def cleanup_orphans(*, dry_run: bool = True, min_age_hours: int = 24) -> dict[str, Any]:
    """Safely prune old unreferenced audio and requeue missing managed files."""
    from src.db import get_session
    from src.models import Track, TrackStatus

    root = Path(MEDIA_DIR)
    result: dict[str, Any] = {
        "dry_run": dry_run, "deleted": 0, "requeued": 0, "skipped": 0,
        "errors": 0, "younger_candidates": [], "preserved_outside_media": [],
    }
    if not root.is_dir():
        raise FileNotFoundError(f"Media root is unavailable: {root}")

    cutoff = time.time() - min_age_hours * 3600
    root_key = root.resolve()
    with get_session() as session:
        # Stream narrow tuples; full Track rows for every file drove peak RSS.
        rows = (
            session.query(Track.id, Track.file_path, Track.blocked)
            .filter(Track.file_path.isnot(None), Track.file_path != "")
            .order_by(Track.id)
            .yield_per(500)
        )
        referenced: set[str] = set()
        requeue_ids: list[int] = []
        for track_id, path, blocked in rows:
            if not path:
                continue
            candidate = Path(path)
            referenced.add(str(candidate.resolve()))
            if _managed_regular_file(candidate, root_key):
                continue
            if candidate.exists() and not _is_managed_path(candidate, root_key):
                result["preserved_outside_media"].append(path)
                result["skipped"] += 1
                continue
            if blocked or candidate.exists():
                continue
            result["requeued"] += 1
            requeue_ids.append(track_id)

        if not dry_run:
            from sqlalchemy import update

            for start in range(0, len(requeue_ids), 500):
                session.execute(
                    update(Track)
                    .where(Track.id.in_(requeue_ids[start:start + 500]))
                    .values(status=TrackStatus.PENDING.value, file_path=None, file_sha256=None)
                )

        for directory, subdirectories, filenames in os.walk(root, followlinks=False):
            subdirectories[:] = [name for name in subdirectories if not (Path(directory) / name).is_symlink()]
            for filename in filenames:
                candidate = Path(directory) / filename
                if candidate.suffix.lower() not in _AUDIO_DOWNLOAD_EXTENSIONS:
                    continue
                if not _managed_regular_file(candidate, root_key) or str(candidate.resolve()) in referenced:
                    continue
                try:
                    if candidate.stat().st_mtime > cutoff:
                        result["skipped"] += 1
                        result["younger_candidates"].append(str(candidate))
                    else:
                        result["deleted"] += 1
                        if not dry_run:
                            candidate.unlink()
                except OSError as exc:
                    logger.warning("Could not inspect orphan %s: %s", candidate, exc)
                    result["errors"] += 1
    return result


def _expand_lb_track_artists(lookback_hours: int = 24, max_artists: int = 50) -> None:
    """For LB-discovered tracks (spotify_uri starts with 'mb:') ingested in the
    last *lookback_hours*, search Spotify by artist name and pull that artist's
    full discography. Skips artists who already have an ARTIST source.

    Capped at *max_artists* unique artists per run to bound API usage.
    """
    from datetime import timedelta
    from src.db import get_session
    from src.models import Track, Source, SourceType

    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    with get_session() as session:
        recent_lb_artists = (
            session.query(Track.artist)
            .filter(Track.spotify_uri.like("mb:%"))
            .filter(Track.created_at >= cutoff)
            .distinct()
            .limit(max_artists)
            .all()
        )
        artist_names = [row[0] for row in recent_lb_artists if row[0]]

        existing_artist_sources = {
            s.name.strip().lower() if s.name else ""
            for s in session.query(Source).filter(Source.source_type == SourceType.ARTIST.value).all()
        }
        new_artist_names = [n for n in artist_names if n.strip().lower() not in existing_artist_sources]

    if not new_artist_names:
        logger.info("LB artist expansion: nothing new to expand")
        return

    logger.info("LB artist expansion: resolving %d new artists via Spotify", len(new_artist_names))

    def _work() -> None:
        from src.ingestion.scraper import SpotifyScraper

        try:
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            sp = scraper.sp
        except Exception as exc:
            logger.warning("LB artist expansion: cannot init Spotify client: %s", exc)
            return

        total_new_tracks = 0
        expanded = 0
        for name in new_artist_names:
            try:
                search_resp = sp.search(q=f'artist:"{name}"', type="artist", limit=1)
            except Exception as exc:
                logger.debug("LB artist expansion: search failed for %r: %s", name, exc)
                continue
            items = ((search_resp or {}).get("artists") or {}).get("items") or []
            if not items:
                logger.debug("LB artist expansion: no Spotify match for %r", name)
                continue
            artist = items[0]
            artist_id = artist.get("id")
            artist_name = artist.get("name") or name
            if not artist_id:
                continue
            try:
                with get_session() as session:
                    added = scraper.expand_artist_discography(session, artist_id, artist_name)
                total_new_tracks += added
                expanded += 1
            except Exception as exc:
                logger.warning("LB artist expansion: expand_artist_discography(%r) failed: %s", artist_name, exc)

        logger.info(
            "LB artist expansion complete: expanded %d/%d artists, %d new tracks queued",
            expanded, len(new_artist_names), total_new_tracks,
        )

    _run_spotify_task("ListenBrainz artist expansion", _work)

def db_backup() -> Optional[str]:
    """Serialize database backups and publish only complete dumps."""
    if not _BACKUP_LOCK.acquire(blocking=False):
        logger.info("Database backup skipped: another backup is already running.")
        return None

    try:
        return _db_backup_locked()
    finally:
        _BACKUP_LOCK.release()


def _db_backup_locked() -> Optional[str]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    unique_id = uuid.uuid4().hex[:8]
    backup_path = BACKUP_DIR / f"musicstream_{timestamp}_{unique_id}.sql.gz"
    temp_path = BACKUP_DIR / f".{backup_path.name}.tmp"

    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        logger.error("DATABASE_URL not set; cannot run pg_dump")
        return None

    import urllib.parse as _urlparse
    _u = _urlparse.urlparse(database_url)
    _pg_env = {**os.environ, "PGPASSWORD": _u.password or ""}
    _pg_cmd = [
        "pg_dump", "-h", _u.hostname or "localhost", "-p", str(_u.port or 5432),
        "-U", _u.username or "musicstream", "-d", _u.path.lstrip("/"),
        # Plain SQL, gzip-compressed by pg_dump itself (client >= 16):
        # ~5x smaller than the raw dumps and restorable with a streamed gunzip.
        "--no-password", "--compress=gzip:6", "--file", str(temp_path),
    ]

    logger.info("Running pg_dump → %s", backup_path)
    try:
        result = run_with_timeout(
            _pg_cmd, env=_pg_env, capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            logger.error("pg_dump failed (exit %d): %s", result.returncode, result.stderr[:500])
            return None
        if not temp_path.is_file() or temp_path.stat().st_size <= 0:
            logger.error("pg_dump reported success but produced no usable dump at %s", temp_path)
            return None
        if not _gzip_intact(temp_path):
            logger.error("pg_dump output at %s is not a complete gzip stream", temp_path)
            return None
        os.replace(temp_path, backup_path)
    except Exception as exc:
        logger.error("pg_dump error: %s", exc, exc_info=True)
        return None
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove incomplete backup %s: %s", temp_path, exc)

    _prune_backups()
    return str(backup_path)

def _gzip_intact(path: Path) -> bool:
    """Equivalent of ``gzip -t``: decompress to EOF without keeping the data."""
    import gzip
    import zlib

    try:
        with gzip.open(path, "rb") as fh:
            while fh.read(1024 * 1024):
                pass
        return True
    except (OSError, EOFError, zlib.error):
        return False


def _backup_files() -> list[Path]:
    """Published dumps, newest first: gzip ``.sql.gz`` and legacy ``.sql``."""
    return sorted(
        (
            f for f in BACKUP_DIR.glob("musicstream_*")
            if f.is_file() and f.name.endswith((".sql", ".sql.gz"))
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _prune_backups() -> None:
    keep_limit = max(1, int(globals().get("BACKUP_KEEP_COUNT", BACKUP_KEEP_COUNT)))
    try:
        backups = _backup_files()
        retention_days = max(
            1, int(globals().get("BACKUP_RETENTION_DAYS", BACKUP_RETENTION_DAYS)),
        )
        today = datetime.now(timezone.utc).date()
        first_retained_day = today - timedelta(days=retention_days - 1)
        daily_backups: dict[date, Path] = {}
        for backup in backups:
            backup_day = datetime.fromtimestamp(
                backup.stat().st_mtime, timezone.utc,
            ).date()
            if first_retained_day <= backup_day <= today:
                daily_backups.setdefault(backup_day, backup)

        verified = sorted(
            (p for p in BACKUP_DIR.glob("musicstream_*.verified") if p.is_file()),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        protected = set(daily_backups.values())
        if backups:
            protected.add(backups[0])
        if verified:
            verified_backup = BACKUP_DIR / verified[0].name.removesuffix(".verified")
            if verified_backup in backups:
                protected.add(verified_backup)
        keep = set(protected)
        for backup in backups:
            backup_day = datetime.fromtimestamp(
                backup.stat().st_mtime, timezone.utc,
            ).date()
            if not first_retained_day <= backup_day <= today:
                continue
            if len(keep) >= keep_limit:
                break
            keep.add(backup)
        for backup_file in backups:
            try:
                if backup_file not in keep:
                    backup_file.unlink()
                    backup_file.with_name(backup_file.name + ".verified").unlink(missing_ok=True)
                    logger.info("Pruned expired backup: %s", backup_file)
            except FileNotFoundError:
                continue
    except Exception as exc:
        logger.warning("Backup pruning failed: %s", exc)


def prune_download_attempts() -> int:
    """Aggregate and delete attempt rows older than the configured retention."""
    if not _DOWNLOAD_ATTEMPT_PRUNE_LOCK.acquire(blocking=False):
        logger.info("Download-attempt pruning skipped: another prune is running.")
        return 0

    try:
        from sqlalchemy import func

        from src.core import config
        from src.db import get_session
        from src.models import DownloadAttempt, DownloadAttemptAggregate

        cutoff = datetime.now(timezone.utc) - timedelta(
            days=max(1, int(config.DOWNLOAD_ATTEMPT_RETENTION_DAYS))
        )
        normalized_method = func.coalesce(DownloadAttempt.method, "unknown")
        with get_session() as session:
            old_groups = session.query(
                normalized_method,
                DownloadAttempt.success,
                func.count(DownloadAttempt.id),
            ).filter(
                DownloadAttempt.attempted_at < cutoff,
            ).group_by(
                normalized_method, DownloadAttempt.success,
            ).all()

            for method, success, count in old_groups:
                aggregate = session.query(DownloadAttemptAggregate).filter_by(
                    method=method, success=success,
                ).with_for_update().one_or_none()
                if aggregate is None:
                    session.add(DownloadAttemptAggregate(
                        method=method, success=success, total_count=int(count),
                    ))
                else:
                    aggregate.total_count += int(count)

            deleted = session.query(DownloadAttempt).filter(
                DownloadAttempt.attempted_at < cutoff,
            ).delete(synchronize_session=False)

        logger.info(
            "Download-attempt retention pruned %d rows older than %d days into %d aggregates",
            deleted, max(1, int(config.DOWNLOAD_ATTEMPT_RETENTION_DAYS)), len(old_groups),
        )
        return int(deleted)
    except Exception as exc:
        logger.error("Download-attempt retention pruning failed: %s", exc, exc_info=True)
        return 0
    finally:
        _DOWNLOAD_ATTEMPT_PRUNE_LOCK.release()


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


def _stream_sql_into_psql(
    dump: Path, command: list[str], env: dict[str, str], timeout: float = 1800,
) -> tuple[int, str]:
    """Feed *dump* (``.sql.gz`` decompressed on the fly, or legacy ``.sql``)
    into psql's stdin in 1 MiB chunks. Never loads the dump into memory and
    never hands psql raw gzip bytes. stdout is discarded and stderr goes to a
    temp file so a chatty restore cannot fill a pipe and deadlock. A timer
    kills psql after *timeout* seconds.
    """
    import gzip
    import shutil
    import tempfile

    opener: Callable[..., Any] = gzip.open if dump.name.endswith(".gz") else open
    with tempfile.TemporaryFile() as err, opener(dump, "rb") as src:
        proc = subprocess.Popen(
            command, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=err,
            start_new_session=os.name == "posix",
        )
        timed_out = threading.Event()

        def terminate() -> None:
            timed_out.set()
            terminate_process_tree(proc)

        watchdog = threading.Timer(timeout, terminate)
        watchdog.start()
        try:
            assert proc.stdin is not None
            try:
                shutil.copyfileobj(src, proc.stdin, 1024 * 1024)
            except BrokenPipeError:
                pass  # psql stopped reading (ON_ERROR_STOP); rc + stderr explain why
            finally:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            returncode = proc.wait()
        finally:
            watchdog.cancel()
            watchdog.join()
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(command, timeout)
        err.seek(0)
        return returncode, err.read().decode("utf-8", "replace")


def verify_backup_restore() -> bool:
    """Check basic restoreability: expected tables and a nonempty tracks table."""
    if not _BACKUP_VERIFY_LOCK.acquire(blocking=False):
        logger.info("Backup restore verification skipped: another verification is running.")
        return False

    scratch_db = f"musicstream_restore_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    created = False
    try:
        backups = _backup_files()
        if not backups:
            logger.error("Backup restore verification failed: no SQL backups found in %s", BACKUP_DIR)
            return False
        latest = backups[0]
        database_url = os.environ.get("DATABASE_URL", "")
        if not database_url:
            logger.error("DATABASE_URL not set; cannot verify backup restore")
            return False

        import urllib.parse as _urlparse
        parsed = _urlparse.urlparse(database_url)
        pg_env = {**os.environ, "PGPASSWORD": parsed.password or ""}
        common = [
            "psql", "-h", parsed.hostname or "localhost", "-p", str(parsed.port or 5432),
            "-U", parsed.username or "musicstream", "-d", "postgres", "--no-password",
            "--set", "ON_ERROR_STOP=1",
        ]

        def run_psql(args: list[str], *, stdin=None) -> subprocess.CompletedProcess:
            return run_with_timeout(
                [*common, *args], env=pg_env, stdin=stdin,
                capture_output=True, text=True, timeout=600,
            )

        create = run_psql(["-c", f"CREATE DATABASE {scratch_db};"])
        if create.returncode != 0:
            logger.error("Could not create restore test database: %s", create.stderr[-1000:])
            return False
        created = True

        restore_rc, restore_err = _stream_sql_into_psql(
            latest,
            [
                "psql", "-q", "-h", parsed.hostname or "localhost", "-p", str(parsed.port or 5432),
                "-U", parsed.username or "musicstream", "-d", scratch_db, "--no-password",
                "--set", "ON_ERROR_STOP=1",
            ],
            pg_env,
        )
        if restore_rc != 0:
            logger.error("Backup restore failed on SQL error: %s", restore_err[-1500:])
            return False

        table_query = (
            "SELECT string_agg(table_name, ',' ORDER BY table_name) "
            "FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'"
        )
        tables_result = run_psql(["-d", scratch_db, "-tAc", table_query])
        if tables_result.returncode != 0:
            logger.error("Could not inspect restored tables: %s", tables_result.stderr[-1000:])
            return False
        restored_tables = set(filter(None, tables_result.stdout.strip().split(",")))
        missing = sorted(set(_EXPECTED_RESTORE_TABLES) - restored_tables)
        if missing:
            logger.error("Backup restore is missing expected tables: %s", ", ".join(missing))
            return False

        count_result = run_psql(["-d", scratch_db, "-tAc", "SELECT count(*) FROM tracks;"])
        if count_result.returncode != 0 or not count_result.stdout.strip().isdigit():
            logger.error("Could not verify restored tracks table: %s", count_result.stderr[-1000:])
            return False
        if int(count_result.stdout.strip()) <= 0:
            logger.error("Backup restore verified schema but tracks table is empty")
            return False

        logger.info(
            "Backup restore verified: %s restored %s tracks and all %d expected tables",
            latest.name, count_result.stdout.strip(), len(_EXPECTED_RESTORE_TABLES),
        )
        marker = latest.with_name(latest.name + ".verified")
        marker.touch(exist_ok=True)
        return True
    except Exception as exc:
        logger.error("Backup restore verification failed: %s", exc, exc_info=True)
        return False
    finally:
        if created:
            try:
                import urllib.parse as _urlparse
                parsed = _urlparse.urlparse(os.environ["DATABASE_URL"])
                pg_env = {**os.environ, "PGPASSWORD": parsed.password or ""}
                cleanup = run_with_timeout(
                    [
                        "psql", "-h", parsed.hostname or "localhost", "-p", str(parsed.port or 5432),
                        "-U", parsed.username or "musicstream", "-d", "postgres", "--no-password",
                        "--set", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {scratch_db};",
                    ],
                    env=pg_env, capture_output=True, text=True, timeout=120,
                )
                if cleanup.returncode != 0:
                    logger.error("Could not drop restore test database %s: %s", scratch_db, cleanup.stderr[-1000:])
            except Exception as exc:
                logger.error("Could not clean restore test database %s: %s", scratch_db, exc)
        _BACKUP_VERIFY_LOCK.release()

# ── Wrapper Tasks ─────────────────────────────────────────────────────────────

def full_download_pipeline() -> None:
    if DISABLE_DOWNLOADS:
        logger.info("Downloads disabled - skipping download pipeline")
        return
    try:
        download_pipeline(run_type="scheduled")
    except Exception as exc:
        logger.error("Full download pipeline error: %s", exc, exc_info=True)

def full_integrity_check() -> None:
    integrity_check()


# ── Upgrade pass (§W3 T20/V11) ────────────────────────────────────────────

_PREMIUM_METHOD_PREFIXES = ("spotiflac_", "librespot")


def upgrade_pass(session) -> int:
    """Requeue downloaded MP3s that came from lossy tiers so the next download
    pass can try to upgrade them to cutoff quality (§W3 T20/V11).

    Single bulk UPDATE — must stay fast at 100k+ row scale. Premium sources
    (SpotiFLAC/librespot) are already at/above cutoff. Noop when
    QUALITY_CUTOFF=flac. Caller owns the transaction.
    """
    from sqlalchemy import and_, or_, select

    from src.core import config

    from src.models import Track, TrackStatus

    if config.QUALITY_CUTOFF != "mp3_320":
        return 0

    # Trickle, don't stampede: cap requeues per run (§W3 T20).
    limit = int(getattr(config, "UPGRADE_PASS_LIMIT", 500))

    not_premium = or_(
        Track.download_method.is_(None),
        Track.download_method == "",
        and_(
            ~Track.download_method.startswith("spotiflac_"),
            ~Track.download_method.startswith("librespot"),
        ),
    )
    ids = (
        session.query(Track.id)
        .filter(
            Track.status == TrackStatus.DOWNLOADED.value,
            Track.format == "mp3",
            Track.blocked.is_(False),
            not_premium,
        )
        .limit(limit)
        .subquery()
    )
    count = (
        session.query(Track)
        .filter(Track.id.in_(select(ids)))
        .update(
            {
                "status": TrackStatus.PENDING.value,
                "attempt_count": 0,
                "last_attempt_at": None,
                "claimed_at": None,
                "heartbeat_at": None,
                "claim_owner": None,
                "daemon_run_id": None,
            },
            synchronize_session=False,
        )
    )
    if count:
        logger.info("[UPGRADE_PASS] requeued %d sub-cutoff track(s)", count)
    return count

def upgrade_pass_scheduled() -> None:
    """§W3 T20 cron wrapper: requeue for the next scheduled pipeline pass."""
    try:
        from src.db import get_session
        with get_session() as session:
            count = upgrade_pass(session)
            session.commit()
        logger.info("Scheduled upgrade pass: %d track(s) requeued", count)
    except Exception as exc:
        logger.error("Scheduled upgrade pass failed: %s", exc, exc_info=True)


def discover_weekly_task() -> None:
    """§W3 T21–T23 cron wrapper: fetch → resolve → queue → export m3u."""
    try:
        from src.db import get_session
        from src.discovery.discover_weekly import DiscoverWeekly
        engine = DiscoverWeekly()
        with get_session() as session:
            summary = engine.run(session)
            session.commit()
        for pl in summary.get("playlists", []):
            logger.info(
                "[DISCOVER_WEEKLY] %s — entries=%d resolved=%d queued=%d",
                pl["name"], pl["entries"], pl["resolved_local"], pl["queued_missing"],
            )
    except Exception as exc:
        logger.error("Discover-weekly task failed: %s", exc, exc_info=True)


def update_ytdlp() -> Optional[dict[str, Any]]:
    """Daily yt-dlp drift check against PyPI (no in-place upgrade).

    yt-dlp breaks against YouTube changes every few weeks (Tier 2/4 went to
    100% failure once, 2026-08-25). The old job ran ``pip install --upgrade``
    inside the container, which could never help: the downloader imports
    ``yt_dlp`` in-process (a new on-disk copy is ignored until restart), the
    container runs as non-root, and the image is rebuilt from the
    requirements.txt pin anyway. Instead, report drift loudly so the operator
    bumps the pin and rebuilds.

    Returns ``{"installed", "latest", "drift"}``, or None if PyPI is unreachable.
    """
    import requests
    import yt_dlp.version

    installed = str(yt_dlp.version.__version__)
    try:
        resp = requests.get("https://pypi.org/pypi/yt-dlp/json", timeout=10)
        resp.raise_for_status()
        latest = str(resp.json()["info"]["version"])
    except Exception as exc:  # noqa: BLE001 — advisory check; never fatal
        logger.info("[YTDLP] PyPI version check skipped: %s", exc)
        return None

    drift = latest != installed
    if drift:
        logger.warning(
            "[YTDLP] installed %s but PyPI has %s — bump yt-dlp in requirements.txt "
            "and rebuild the daemon image",
            installed, latest,
        )
    else:
        logger.info("[YTDLP] up to date (%s)", installed)
    return {"installed": installed, "latest": latest, "drift": drift}


def _spotify_token_alert_state_path():
    from pathlib import Path

    return Path(os.environ.get("SPOTIFY_TOKEN_ALERT_STATE_PATH", str(LOG_DIR / "spotify_token_alert_state.json")))


def _read_spotify_token_alert_state() -> dict:
    import json

    path = _spotify_token_alert_state_path()
    try:
        if not path.exists():
            return {}
        with path.open(encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _write_spotify_token_alert_state(state: dict) -> None:
    import json
    import tempfile

    path = _spotify_token_alert_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)
        os.replace(tmp_path, path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _handle_spotify_token_probe_result(result: dict, *, context: str) -> None:
    """Alert once per degraded Spotify refresh-token episode."""
    degraded = bool(result.get("degraded"))
    state = _read_spotify_token_alert_state()
    active = bool(state.get("active"))

    if degraded:
        if active:
            return
        detail = (
            f"context={context}; present={result.get('present')}; "
            f"hours_left={result.get('hours_left')}; refreshed={result.get('refreshed')}"
        )
        try:
            from src.services.notify import notify_failure
            notify_failure("Spotify refresh token needs login", detail=detail)
        except Exception as exc:
            logger.debug("spotify-token webhook skipped: %s", exc)
        _write_spotify_token_alert_state(
            {
                "active": True,
                "first_seen_at": datetime.now(timezone.utc).isoformat(),
                "last_context": context,
            }
        )
        return

    if active:
        state["active"] = False
        state["resolved_at"] = datetime.now(timezone.utc).isoformat()
        state["last_context"] = context
        _write_spotify_token_alert_state(state)


def probe_spotify_token() -> None:
    """§W3 T18/V13 hourly early-warning: refresh-or-alert on near-expiry.

    Scheduled hourly in the daemon; also safe to call manually.
    """
    try:
        from src.ingestion.spotify_auth import probe_token
        result = probe_token(refresher=_default_token_refresher)
        _handle_spotify_token_probe_result(result, context="hourly_probe")
        if result.get("degraded"):
            logger.warning("[TOKEN_WARN] degraded token state: %s", result)
        else:
            logger.debug("Token probe healthy: %s", result)
    except Exception as exc:
        logger.warning("Spotify token probe failed: %s", exc)


def refresh_spotify_token_if_expired(max_age_hours: float = 0) -> dict:
    """Refresh the Spotify cache when missing, expired, or below a caller threshold.

    This is the startup/request-path companion to the hourly early-warning
    probe. It prevents a reboot from running Spotify sync against an expired
    cache, without refreshing on every dashboard status poll.
    """
    try:
        from src.ingestion.spotify_auth import probe_token
        result = probe_token(refresher=_default_token_refresher, max_age_hours=max_age_hours)
        _handle_spotify_token_probe_result(result, context="freshness_probe")
        if result.get("refreshed"):
            logger.info("Spotify token cache refreshed by freshness probe.")
        elif result.get("degraded"):
            logger.warning("[TOKEN_WARN] Spotify token refresh failed during freshness probe: %s", result)
        return result
    except Exception as exc:
        logger.warning("Spotify token freshness-refresh probe failed: %s", exc)
        result = {"present": False, "hours_left": None, "degraded": True, "refreshed": False}
        _handle_spotify_token_probe_result(result, context="freshness_probe_exception")
        return result


def _default_token_refresher() -> bool:
    """Silent Spotify token refresh via the token endpoint.

    The cached token may originate from EITHER a PKCE (public) or an
    authorization-code (confidential) app: Spotify rejects a secretless
    refresh for confidential clients with invalid_request/400. Send
    client_secret whenever one is configured. Rewrites the cache
    atomically and honors Spotify's optional refresh-token rotation.
    """
    import json
    import os
    import tempfile
    import time

    import requests
    from src.rate_limiter import get_adaptive_provider_limiter

    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()

    client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
    if not client_id:
        return False
    cache_path = os.environ.get("SPOTIFY_TOKEN_CACHE", "./spotify_token.json")
    if cache_path == "/app/spotify_token.json":
        cache_path = "./spotify_token.json"

    try:
        with open(cache_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    refresh_token = data.get("refresh_token")
    if not refresh_token:
        return False

    try:
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
        if client_secret:  # confidential-client tokens REQUIRE the secret on refresh
            payload["client_secret"] = client_secret
        resp = get_adaptive_provider_limiter().observe_call(
            "spotify_api",
            requests.post,
            "https://accounts.spotify.com/api/token",
            data=payload,
            timeout=15,
        )
    except requests.RequestException:
        return False
    if resp.status_code != 200:
        logger.warning("Spotify token refresh HTTP %d", resp.status_code)
        return False

    tok = resp.json()
    data["access_token"] = tok.get("access_token")
    data["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    if tok.get("scope"):
        data["scope"] = tok["scope"]
    if tok.get("refresh_token"):  # rotation - always keep the newest
        data["refresh_token"] = tok["refresh_token"]

    # Write to tmp first, then COPY IN PLACE. os.replace/atomic-rename would
    # swap the inode, which silently desynchronises single-file Docker bind
    # mounts (container keeps reading the stale pre-rename file). copyfile
    # truncates+writes the SAME inode, so host and container stay in lockstep
    # and concurrent readers never see a half-file (worst case: one partial
    # read between truncate and flush — same risk profile as spotipy's own
    # CacheFileHandler, which writes in-place too).
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(cache_path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        import shutil
        shutil.copyfile(tmp_path, cache_path)
    except OSError:
        return False
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    return True
# ── Run Recording ─────────────────────────────────────────────────────────────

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
    from datetime import timedelta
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
                except Exception as exc:
                    logger.debug("run-summary webhook skipped: %s", exc)
    except Exception as exc:
        logger.warning("Could not record run completion: %s", exc)
