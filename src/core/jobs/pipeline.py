import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from src.core.config import (
    LOG_DIR, DOWNLOAD_PIPELINE_MAX_SECONDS, DOWNLOAD_PIPELINE_MAX_TRACKS, DOWNLOAD_PROGRESS_STALE_CHECKS_REQUIRED,
)
from sqlalchemy.exc import SQLAlchemyError

from src.core import config as _config

from src.core.jobs._common import _ACTIVE_RUN_IDS, _DOWNLOAD_PIPELINE_LOCK, _as_utc, _record_run_complete, _record_run_start, _record_run_track_outcome, _refresh_run_outcome_counters, download_progress_max_stale_hours, download_progress_startup_grace_seconds, logger, stale_download_minutes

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
    if not _config.DISABLE_DOWNLOADS and eligible_pending > 0 and past_startup_grace:
        progress_fresh = last_success_at is not None and last_success_at >= success_cutoff

    return {
        "downloads_disabled": bool(_config.DISABLE_DOWNLOADS),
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
    downloaded = failed = lib_dl = lib_fail = 0
    phase_errors: list[str] = []
    _merged = False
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
            except (SQLAlchemyError, RuntimeError, OSError, ValueError) as exc:
                logger.error("librespot sweep failed (non-fatal): %s", exc, exc_info=True)
                phase_errors.append(f"librespot:{type(exc).__name__}")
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

        concurrent_sweep = os.environ.get(
            "LIBRESPOT_SWEEP_CONCURRENT", "false",
        ).lower() in ("1", "true", "yes", "on")
        tier0_external = os.environ.get("TIER0_EXTERNAL", "").lower() in ("1", "true", "yes", "on")
        if tier0_external:
            logger.info("Tier0 external (sidecar owns the librespot sweep); skipping in-process phase.")
        if concurrent_sweep and not max_tracks and not tier0_external:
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
                except (SQLAlchemyError, RuntimeError, OSError, ValueError) as exc:
                    logger.error("batch sweep failed (non-fatal): %s", exc, exc_info=True)
                    phase_errors.append(f"batch:{type(exc).__name__}")
                    downloaded, failed = 0, 0
                lib_dl, lib_fail = _lib_future.result()
        else:
            remaining_tracks = (
                max(0, max_tracks) if max_tracks else 0
            )
            budget = _librespot_budget()
            if tier0_external:
                pass  # sidecar owns Tier0 (T5.2)
            elif budget > 0 and (not max_tracks or remaining_tracks > 0):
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
                except (SQLAlchemyError, RuntimeError, OSError, ValueError) as exc:
                    logger.error("batch sweep failed (non-fatal): %s", exc, exc_info=True)
                    phase_errors.append(f"batch:{type(exc).__name__}")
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
        _merged = True

        _log_burn_rate()
    except (SQLAlchemyError, RuntimeError, OSError, ValueError) as exc:
        logger.error("Download pipeline failed: %s", exc, exc_info=True)
        phase_errors.append(f"pipeline:{type(exc).__name__}")
        if not _merged:
            downloaded += lib_dl
            failed += lib_fail
    if phase_errors and run_id is not None:
        try:
            from src.db import get_session as _gs
            from src.models import DaemonRun as _DR

            with _gs() as _session:
                _run = _session.get(_DR, run_id) if _session is not None else None
                if _run is not None:
                    _run.notes = "; ".join(phase_errors)[:500]
        except (SQLAlchemyError, RuntimeError, OSError) as exc:
            logger.debug("Could not record pipeline phase errors: %s", exc)
    return downloaded, failed


def full_download_pipeline() -> None:
    if _config.DISABLE_DOWNLOADS:
        logger.info("Downloads disabled - skipping download pipeline")
        return
    try:
        download_pipeline(run_type="scheduled")
    except (SQLAlchemyError, RuntimeError, OSError, ValueError) as exc:
        logger.error("Full download pipeline error: %s", exc, exc_info=True)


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
