# ruff: noqa: F401  (facade re-exports)
"""Facade: re-exports every name formerly in src/core/tasks.py.

Split into src/core/jobs/ (T6); daemon/tests keep importing from here.
"""
from src.core.jobs._common import (_spotify_task_min_token_hours, _int_env, stale_download_minutes, download_progress_max_stale_hours, download_progress_startup_grace_seconds, _as_utc, _run_spotify_task, pause_on_no_internet, _get_db_track_count, _get_last_daemon_run, _get_errors_log_size, _record_run_track_outcome, _refresh_run_outcome_counters, _record_run_start, _close_orphaned_runs, _record_run_complete)
from src.core.jobs.sync import (spotify_incremental_sync, spotify_saved_albums_sync, spotify_followed_artists_sync, spotify_liked_artists_expand, maybe_run_full_backfill)
from src.core.jobs.pipeline import (cleanup_stale_temp_files, reset_orphaned_downloads, requeue_stale_downloads, reconcile_download_intents, get_download_liveness, _download_progress_alert_state_path, _read_download_progress_alert_state, _write_download_progress_alert_state, monitor_download_progress, reset_failed_tracks, block_track, unblock_track, auto_block_if_exhausted, _log_burn_rate, download_pipeline, _run_download_pipeline, full_download_pipeline, upgrade_pass, upgrade_pass_scheduled)
from src.core.jobs.discovery import (listenbrainz_discovery, orphan_file_inventory, log_orphan_file_inventory, _expand_lb_track_artists, discover_weekly_task)
from src.core.jobs.integrity import (integrity_check, _invalid_metadata_filter, _spotify_metadata_client, validate_invalid_tracks, _is_managed_path, _managed_regular_file, _managed_audio_file, cleanup_invalid_tracks, cleanup_orphans, full_integrity_check)
from src.core.jobs.backups import (db_backup, _db_backup_locked, _gzip_intact, _backup_files, _prune_backups, prune_download_attempts, _stream_sql_into_psql, verify_backup_restore)
from src.core.jobs.token import (_spotify_token_alert_state_path, _read_spotify_token_alert_state, _write_spotify_token_alert_state, _handle_spotify_token_probe_result, probe_spotify_token, refresh_spotify_token_if_expired, _default_token_refresher)
from src.core.jobs.ops import (update_ytdlp, archive_manifest_scheduled)
from src.core.config import (  # noqa: F401  (patch compat)
    BACKUP_DIR,
    BACKUP_KEEP_COUNT,
    BACKUP_RETENTION_DAYS,
    DISABLE_DOWNLOADS,
    DOWNLOAD_PIPELINE_MAX_SECONDS,
    DOWNLOAD_PIPELINE_MAX_TRACKS,
    DOWNLOAD_PROGRESS_STALE_CHECKS_REQUIRED,
    LOG_DIR,
    MEDIA_DIR,
    SPOTIFY_CLIENT_ID,
    SPOTIFY_HTTP_TIMEOUT_SECONDS,
)
from src.core.jobs._common import (  # noqa: F401
    _ACTIVE_RUN_IDS,
    _AUDIO_DOWNLOAD_EXTENSIONS,
    _BACKUP_LOCK,
    _BACKUP_VERIFY_LOCK,
    _DOWNLOAD_ATTEMPT_PRUNE_LOCK,
    _DOWNLOAD_PIPELINE_LOCK,
    _EXPECTED_RESTORE_TABLES,
    _PREMIUM_METHOD_PREFIXES,
    _QUARANTINED_AUDIO_RE,
    _SPOTIFY_TASK_LOCK,
    logger,
)
