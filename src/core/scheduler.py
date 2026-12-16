"""Scheduler job registration + advisory locks (extracted from daemon.py, T1.1).

Shared by the daemon lifespan and the standalone scheduler process (T2).
"""
from typing import Any, Callable

from apscheduler.schedulers.background import BackgroundScheduler

from src.core.config import ORPHAN_INVENTORY_INTERVAL_DAYS


def register_jobs(scheduler: BackgroundScheduler, tasks: Any, *, monitor_progress: Callable[[], Any], listen_history_sync: Callable[[], Any], tracemalloc_dump: Callable[[], Any]) -> None:
    # The default in-memory job store does not replay ticks missed while the
    # process is stopped. misfire_grace_time=3600 only covers delayed execution
    # while this scheduler process is still alive.
    GRACE = 3600
    scheduler.add_job(tasks.spotify_incremental_sync, "cron", minute="*/15", id="spotify_sync", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.spotify_saved_albums_sync, "cron", hour="*/6", id="saved_albums_sync", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.spotify_followed_artists_sync, "cron", day_of_week="sun", hour=6, id="followed_artists_sync", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.spotify_liked_artists_expand, "cron", hour=2, id="liked_artists_expand", replace_existing=True, misfire_grace_time=GRACE)  # LIKED_ARTISTS_EXPAND_V1
    # Runs every 4 hours (00:00, 04:00, 08:00, 12:00, 16:00, 20:00 SGT),
    # allowing the yt-dlp batch to process volume between librespot sweeps.
    scheduler.add_job(tasks.full_download_pipeline, "cron", hour="*/4", id="download_pipeline", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.requeue_stale_downloads, "interval", minutes=15, id="stale_download_requeue", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(
        monitor_progress,
        "interval",
        minutes=15,
        id="download_progress_monitor",
        replace_existing=True,
        misfire_grace_time=GRACE,
    )
    scheduler.add_job(tasks.cleanup_stale_temp_files, "interval", minutes=15, id="temp_file_cleanup", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.listenbrainz_discovery, "cron", hour=4, id="lb_discovery", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(listen_history_sync, "cron", hour=4, minute=30, id="lb_history_sync", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.full_integrity_check, "cron", day_of_week="wed,sun", hour=5, id="integrity_check", replace_existing=True, misfire_grace_time=GRACE)
    # Daily (not weekly) backstop: even with Step 7's parallel fire-and-forget
    # backup on every startup, a daemon that stays up for days without a
    # restart would otherwise wait a full week for this cron to catch it.
    scheduler.add_job(tasks.db_backup, "cron", hour=5, id="db_backup", replace_existing=True, misfire_grace_time=GRACE)
    # Verify an actual restore on the first day of each month, after the 05:00 backup.
    scheduler.add_job(tasks.verify_backup_restore, "cron", day=1, hour=6, id="backup_restore_verify", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.prune_download_attempts, "cron", hour=5, minute=30, id="download_attempt_prune", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(
        tasks.log_orphan_file_inventory,
        "interval",
        days=ORPHAN_INVENTORY_INTERVAL_DAYS,
        id="orphan_file_inventory",
        replace_existing=True,
        misfire_grace_time=GRACE,
    )
    # §W3 T18/V13: hourly token early-warning probe.
    scheduler.add_job(tasks.probe_spotify_token, "interval", hours=1, id="token_probe", replace_existing=True, misfire_grace_time=GRACE)
    scheduler.add_job(tasks.archive_manifest_scheduled, "cron", hour=3, id="archive_manifest", replace_existing=True, misfire_grace_time=GRACE)
    # §W3 T20: weekly quality-upgrade requeue before the next 4-hourly pipeline pass.
    scheduler.add_job(tasks.upgrade_pass_scheduled, "cron", day_of_week="sat", hour=2, id="upgrade_pass", replace_existing=True, misfire_grace_time=GRACE)
    # §W3 T23: troi generates weekly playlists on Mondays; daily runs are
    # idempotent (newest-per-kind dedupe) and also catch Daily Jams plus any
    # Monday the daemon or ListenBrainz was unreachable.
    scheduler.add_job(tasks.discover_weekly_task, "cron", hour=6, minute=30, id="discover_weekly", replace_existing=True, misfire_grace_time=GRACE)
    # Self-heal: keep yt-dlp fresh so YouTube tiers never rot again (§W3 ops).
    scheduler.add_job(tasks.update_ytdlp, "cron", hour=7, id="ytdlp_update", replace_existing=True, misfire_grace_time=GRACE)
    # Hourly RSS history is cheap; allocation details require opt-in heap tracing.
    scheduler.add_job(tracemalloc_dump, "interval", hours=1, id="tracemalloc_dump", replace_existing=True, misfire_grace_time=GRACE)



# ── PostgreSQL advisory locks (T2) ────────────────────────────────────────────
# Single-host multi-process coordination without Redis: the scheduler process
# holds SCHEDULER_LOCK_KEY for its lifetime; exactly one uvicorn worker holds
# STARTUP_LOCK_KEY and runs boot maintenance. Keys are arbitrary ints < 2^31.
SCHEDULER_ADVISORY_LOCK_KEY = 727001
STARTUP_ADVISORY_LOCK_KEY = 727002


def _psycopg2_dsn() -> str:
    import os

    url = os.environ["DATABASE_URL"]
    return url.replace("postgresql+psycopg2://", "postgresql://", 1)


def try_acquire_advisory_lock(key: int) -> Any | None:
    """Return a live psycopg2 connection holding `key`, or None if held."""
    import psycopg2  # type: ignore[import-untyped]

    conn = psycopg2.connect(_psycopg2_dsn())
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            row = cur.fetchone()
        conn.commit()
        if row and row[0]:
            return conn
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        return None
    conn.close()
    return None


def advisory_lock_is_held(key: int) -> bool:
    """True when some process currently holds advisory lock `key`."""
    import psycopg2  # type: ignore[import-untyped]

    conn = psycopg2.connect(_psycopg2_dsn())
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype='advisory' "
                "AND classid=0 AND objid=%s AND granted",
                (key,),
            )
            row = cur.fetchone()
        return bool(row and row[0])
    finally:
        conn.close()
