"""
musicstream/ingestion/downloader.py — 5-tier download orchestrator

Implements the full tier chain for downloading tracks:
  Tier 0: librespot serial pre-sweep
  Tier 1: SpotiFLAC — lossless provider chain
  Tier 2: yt-dlp + ytmusicapi
  (Tier 3 spotDL retired in B1, 2026-12)
  Tier 4: yt-dlp direct YouTube search (skipped after a bot challenge)
  Tier 5: validated yt-dlp SoundCloud

After repeated complete content-miss passes: status='failed', log [DOWNLOAD_FAIL].
MAX_CONCURRENT parallel workers via ThreadPoolExecutor.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, cast

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from src.exceptions import OrganiserError, TaggingError
from src.models import DownloadAttempt, Source, Track, TrackStatus, track_sources
from src.rate_limiter import (
    AdaptiveProviderLimiter,
    classify_provider_failure,
    get_adaptive_provider_limiter,
    is_youtube_bot_challenge,
)
from src.ingestion import tier_errors as te
logger = logging.getLogger("src.ingestion.downloader")
errors_logger = logging.getLogger("errors")
logger = logging.getLogger(__name__)


errors_logger = logging.getLogger("errors")

# ── librespot optional import (Tier 0: direct Spotify CDN) ───────────────────


try:
    from ytmusicapi import YTMusic  # type: ignore[import-untyped]  # noqa: F401
    YTMUSICAPI_AVAILABLE = True
except ImportError:
    YTMUSICAPI_AVAILABLE = False
    logger.warning("ytmusicapi not available; Tier 2 will be skipped")

# ── Constants ───────────────────────────────────────────────────────────────────


_PENDING_CHUNK_SIZE = 1000


_DEFAULT_CONTENT_FAILURE_PASSES = 6


_DEFAULT_TRANSIENT_RETRY_BASE_MINUTES = 30


_DEFAULT_TRANSIENT_RETRY_MAX_MINUTES = 1440


def _content_failure_threshold() -> int:
    try:
        return max(1, int(os.environ.get("CONTENT_FAILURE_PASSES", str(_DEFAULT_CONTENT_FAILURE_PASSES))))
    except ValueError:
        return _DEFAULT_CONTENT_FAILURE_PASSES


def _transient_retry_delay_minutes(failure_count: int) -> int:
    try:
        base = max(1, int(os.environ.get("TRANSIENT_RETRY_BASE_MINUTES", str(_DEFAULT_TRANSIENT_RETRY_BASE_MINUTES))))
        maximum = max(base, int(os.environ.get("TRANSIENT_RETRY_MAX_MINUTES", str(_DEFAULT_TRANSIENT_RETRY_MAX_MINUTES))))
    except ValueError:
        base, maximum = _DEFAULT_TRANSIENT_RETRY_BASE_MINUTES, _DEFAULT_TRANSIENT_RETRY_MAX_MINUTES
    return min(base * (2 ** min(max(failure_count - 1, 0), 12)), maximum)


_CONTENT_FAILURE_REASONS = {
    te.NO_CANDIDATES,
    te.CONTENT_MISS,
    te.REGION_UNAVAIL,
    te.NO_SOURCE_ID,
    te.NONMUSIC_SKIP,
    te.UNKNOWN_TIER_FAIL,
}


_TRANSIENT_FAILURE_REASONS = {
    te.NOT_AVAILABLE,
    te.CIRCUIT_OPEN,
    te.THROTTLE_SKIP,
    te.RATE_LIMITED,
    te.BOT_CHALLENGE,
    te.AUTH_FAILURE,
    te.FFMPEG_FAIL,
    te.EMPTY_STREAM,
    te.STREAM_ERROR,
    "provider_error",
    "timeout",
    "network_error",
    "service_unavailable",
}

# Worker concurrency — configurable via environment variable
# Default: 4 workers, can be increased to 6 or 8 for faster downloads
# Note: Increasing significantly may trigger API rate limits


MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT_WORKERS", "4"))


from src.ingestion import librespot_session  # noqa: E402,F401
from src.ingestion.claims import (  # noqa: E402,F401
    _DownloadClaimHeartbeat,
    _claim_heartbeat_local,
    _active_claim_owners,
    _active_claim_owner,
    _claim_owner,
    _clear_download_claim,
    _lock_current_download_claim,
    _renew_download_claim,
    _shutting_down,
    _utcnow,
    request_shutdown,
)
from src.ingestion.librespot_session import (  # noqa: E402,F401
    LIBRESPOT_AVAILABLE,
    _LIBRESPOT_KILL_GRACE_S,
    _LIBRESPOT_SEMAPHORE,
    _LibrespotSession,
    _ensure_librespot_available,
    _get_librespot_session,
    _librespot_kill_event,
    _librespot_session,
)
from src.ingestion.tiers.librespot import LibrespotTierMixin  # noqa: E402,F401
from src.ingestion.tiers.spotiflac import (  # noqa: E402,F401
    SPOTIFLAC_AVAILABLE,
    _SPOTIFLAC_PARAMS,
    _SpotiFLAC,
    SpotiFLACTierMixin,
)
from src.ingestion.tiers.ytdlp import (  # noqa: E402,F401
    TEMP_DIR,
    YtdlpTiersMixin,
    _DURATION_TOLERANCE_S,
    _MAX_CANDIDATE_DURATION_REJECTIONS,
    _YoutubeCookieWarningLogger,
    _yt_dlp_extractor_args,
)


PRIORITY_SOURCE_TYPES = ("liked", "playlist")


def _priority_exists():
    """Correlated EXISTS: track is linked to a liked/playlist source."""
    return exists(
        select(1).where(
            and_(
                track_sources.c.track_id == Track.id,
                Source.id == track_sources.c.source_id,
                Source.source_type.in_(PRIORITY_SOURCE_TYPES),
            )
        )
    )


def _track_is_priority(session: Session, track_id: int) -> bool:
    row = session.execute(
        select(track_sources.c.track_id)
        .join(Source, Source.id == track_sources.c.source_id)
        .where(
            track_sources.c.track_id == track_id,
            Source.source_type.in_(PRIORITY_SOURCE_TYPES),
        )
        .limit(1)
    ).first()
    return row is not None




def _lane_page(session, cursors, limit, retry_cutoff, *, require_spotify_id=False):
    """Next bounded page: priority lane first, then backlog (id cursors)."""
    for lane in ("priority", "backlog"):
        stmt = (
            select(Track.id, Track.spotify_id, Track.title)
            .where(
                Track.id > cursors[lane],
                Track.status == TrackStatus.PENDING.value,
                Track.blocked.is_(False),  # §W3 V7
                or_(Track.next_retry_at.is_(None), Track.next_retry_at <= retry_cutoff),
            )
            .order_by(Track.id)
            .limit(limit)
        )
        if require_spotify_id:
            stmt = stmt.where(Track.spotify_id.isnot(None), Track.spotify_id != "")
        stmt = stmt.where(_priority_exists() if lane == "priority" else ~_priority_exists())
        rows = list(session.execute(stmt))
        if rows:
            cursors[lane] = rows[-1][0]
            return rows
    return []


class DownloadOrchestrator(LibrespotTierMixin, SpotiFLACTierMixin, YtdlpTiersMixin):
    """
    5-tier download orchestrator.

    Downloads all pending tracks in parallel batches of MAX_CONCURRENT.
    Each track runs through the full tier chain; a single track failure
    never raises an exception that stops other downloads.
    """

    MAX_CONCURRENT: int = MAX_CONCURRENT

    # Thread-local channel: a tier records WHY it returned None so the download
    # loop can persist the real reason into download_attempts.error instead of a
    # generic placeholder (Oracle review). Class-level so it survives
    # DownloadOrchestrator.__new__(...) used in tests and is per-thread-isolated
    # across the worker pool.
    _fail_tls = threading.local()

    def __init__(self, daemon_run_id: Optional[int] = None) -> None:
        self._daemon_run_id = daemon_run_id

        # Check if Tier 1 (SpotiFLAC) is enabled
        self._tier1_enabled = os.environ.get("ENABLE_TIER1", "true").lower() == "true"
        logger.info("Tier 1 (SpotiFLAC) %s", "enabled" if self._tier1_enabled else "disabled via ENABLE_TIER1=false")

        # SpotiFLAC sub-provider list (controllable via env).
        # Default skips tidal+amazon — Tidal mirrors are returning 403/502/timeouts
        # cluster-wide and Amazon Songlink resolution is broken upstream.
        # Default also skips YouTube here because Tier 2/4 already cover YouTube
        # with a more controllable path. Keep Tier 1 focused on FLAC-capable
        # providers and only opt into spotiflac-youtube explicitly.
        # Override with: SPOTIFLAC_SERVICES=qobuz,deezer,tidal,amazon,youtube
        _raw_services = os.environ.get("SPOTIFLAC_SERVICES", "qobuz,deezer")
        requested_services = [
            s.strip().lower() for s in _raw_services.split(",") if s.strip()
        ] or ["qobuz", "deezer"]

        qobuz_email = os.environ.get("QOBUZ_EMAIL", "").strip()
        qobuz_password_md5 = os.environ.get("QOBUZ_PASSWORD_MD5", "").strip()
        filtered_services = []
        for service in requested_services:
            if service == "qobuz" and (not qobuz_email or not qobuz_password_md5):
                logger.info("Skipping SpotiFLAC provider qobuz: QOBUZ_EMAIL/QOBUZ_PASSWORD_MD5 not configured.")
                continue
            filtered_services.append(service)

        self._spotiflac_services = filtered_services
        if self._tier1_enabled and not self._spotiflac_services:
            self._tier1_enabled = False
            logger.warning("Tier 1 (SpotiFLAC) auto-disabled: no usable providers configured.")

        provider_label = ",".join(self._spotiflac_services) if self._spotiflac_services else "<none>"
        logger.info("SpotiFLAC providers (in order): %s", provider_label)

        self._provider_limiter = get_adaptive_provider_limiter()
        os.makedirs(TEMP_DIR, exist_ok=True)

        # Track ephemeral cookies copies so they can be cleaned at exit.
        # Every yt-dlp invocation gets its own writable snapshot so concurrent
        # yt-dlp cookie-jar updates cannot race through a shared file.
        self._tmp_cookie_files: set[str] = set()
        self._cookie_snapshot_lock = threading.Lock()
        self._cookie_snapshot_sources: dict[str, tuple[str, int, int, int, int]] = {}
        self._stale_cookie_sources: dict[str, tuple[str, int, int, int, int]] = {}

        # Lazy-init tagger and organiser from env vars.
        # Imported here to avoid circular imports at module level.
        from src.ingestion.tagger import MetadataTagger
        from src.ingestion.organiser import FileOrganiser

        self._tagger = MetadataTagger(
            acoustid_api_key=os.environ.get("ACOUSTID_API_KEY", ""),
        )
        # MEDIA_DIR is the container-internal mount point (always /media).
        # EXTERNAL_MEDIA_DRIVE is the HOST path — wrong inside the container.
        media_drive = os.environ.get("MEDIA_DIR") or os.environ.get("EXTERNAL_MEDIA_DRIVE", "/media")
        self._organiser = FileOrganiser(media_drive=media_drive)

    def _lyrics_fetcher(self):
        fetcher = getattr(self, "_lyrics", None)
        if fetcher is None:
            from src.ingestion.lyrics import LyricsFetcher
            fetcher = self._lyrics = LyricsFetcher()
        return fetcher

    def _provider_limiter_instance(self) -> AdaptiveProviderLimiter:
        """Return the process-wide limiter, including for test __new__ instances."""
        return getattr(self, "_provider_limiter", get_adaptive_provider_limiter())

    # ── Public API ─────────────────────────────────────────────────────────────

    def download_pending(
        self,
        session: Session,
        *,
        deadline: float | None = None,
        max_tracks: int = 0,
    ) -> tuple[int, int]:
        """
        Download pending tracks in bounded pages and worker batches.

        Returns:
            (downloaded, failed) counts.
        """
        # Tracks left in DOWNLOADING from a previous crashed/restarted run are
        # permanently stuck — no worker will pick them up again.  Reset them here
        # before querying PENDING so they re-enter the queue this run.
        #
        # CRITICAL race fix (audit #11): the previous version reset EVERY row
        # in DOWNLOADING state. If two scheduler runs (or a manual /sync
        # trigger landing on top of a cron-run) overlapped, the second run
        # would yank tracks out from under workers in the FIRST run, causing
        # double downloads, orphaned temp files, and DB UPDATE conflicts.
        #
        # Fix: only reset rows whose updated_at is older than the worker
        # heartbeat window (default 30 min). A live worker bumps updated_at
        # on each tier transition + on success/failure — anything older than
        # 30 min is provably crashed.
        from datetime import timedelta
        stuck_cutoff = datetime.now(timezone.utc) - timedelta(minutes=30)
        stuck_result = session.execute(
            update(Track)
            .where(
                Track.status == TrackStatus.DOWNLOADING.value,
                or_(
                    Track.heartbeat_at < stuck_cutoff,
                    (Track.heartbeat_at.is_(None)) & (Track.updated_at < stuck_cutoff),
                ),
            )
            .values(
                status=TrackStatus.PENDING.value,
                claimed_at=None,
                heartbeat_at=None,
                claim_owner=None,
                daemon_run_id=None,
            )
            .execution_options(synchronize_session=False)
        )
        stuck_count = cast(CursorResult, stuck_result).rowcount or 0
        if stuck_count:
            session.commit()
            logger.info(
                "Reset %d stuck DOWNLOADING tracks (updated_at < %s) to PENDING",
                stuck_count, stuck_cutoff.isoformat(),
            )

        # P2-4 memory fix: hydrate only Track.id, and (B1) page through the
        # pending set with a keyset cursor (Track.id > last_id) so a 100k+
        # backlog never materialises as one Python list.
        retry_cutoff = _utcnow()

        max_tracks = max(0, int(max_tracks))
        admitted = 0

        _lane_cursors = {"priority": 0, "backlog": 0}

        def _next_chunk(_last_id: int = 0) -> list[int]:
            if deadline is not None and time.monotonic() >= deadline:
                return []
            limit = _PENDING_CHUNK_SIZE
            if max_tracks:
                limit = min(limit, max_tracks - admitted)
            if limit <= 0:
                return []
            rows = _lane_page(session, _lane_cursors, limit, retry_cutoff)
            session.commit()
            return [row[0] for row in rows]

        chunk = _next_chunk(0)
        if not chunk:
            logger.info("No pending tracks to download.")
            return 0, 0

        logger.info("Starting download sweep of pending tracks (chunk size %d).", _PENDING_CHUNK_SIZE)

        downloaded = 0
        failed = 0

        # Use a fresh session per thread to avoid cross-thread session sharing
        from src.db import get_session  # local import to avoid circular deps

        def _download_one(track_id: int) -> bool:
            """Download a single track in its own session. Never raises."""
            try:
                with get_session() as thread_session:
                    track = thread_session.get(Track, track_id)
                    if track is None:
                        logger.warning("Track id=%d not found in DB; skipping.", track_id)
                        return False
                    return self.download_track(track, thread_session)
            except Exception as exc:
                logger.error(
                    "Unhandled exception downloading track id=%d: %s",
                    track_id,
                    exc,
                    exc_info=True,
                )
                return False

        # One pool for the whole sweep; work is still fed MAX_CONCURRENT at a
        # time with a pause between batches to stay under provider rate limits.
        batch_size = MAX_CONCURRENT
        batch_num = 0
        stopped = False
        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT) as executor:
            while chunk and not stopped:
                for start_idx in range(0, len(chunk), batch_size):
                    if _shutting_down.is_set():
                        logger.warning(
                            "Shutdown requested; stopping download_pending after %d batches.",
                            batch_num,
                        )
                        stopped = True
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        logger.info("Download sweep deadline reached; stopping new work.")
                        stopped = True
                        break
                    if batch_num:
                        # Reduced to 5 seconds for 10+ workers - balances speed + API safety
                        delay_seconds = 3 if MAX_CONCURRENT >= 6 else (5 if MAX_CONCURRENT >= 10 else 10)
                        logger.debug("Pausing %d seconds before next batch...", delay_seconds)
                        time.sleep(delay_seconds)
                        if deadline is not None and time.monotonic() >= deadline:
                            logger.info("Download sweep deadline reached during batch pause.")
                            stopped = True
                            break
                    batch_num += 1
                    batch_track_ids = chunk[start_idx:start_idx + batch_size]
                    if max_tracks:
                        batch_track_ids = batch_track_ids[:max_tracks - admitted]
                    if not batch_track_ids:
                        stopped = True
                        break
                    admitted += len(batch_track_ids)
                    logger.info("Processing batch %d (%d tracks)", batch_num, len(batch_track_ids))

                    futures = {executor.submit(_download_one, tid): tid for tid in batch_track_ids}
                    for future in as_completed(futures):
                        tid = futures[future]
                        try:
                            success = future.result()
                        except Exception as exc:
                            logger.error(
                                "Future for track id=%d raised unexpectedly: %s", tid, exc
                            )
                            success = False

                        if success:
                            downloaded += 1
                        else:
                            failed += 1
                if not stopped and (not max_tracks or admitted < max_tracks):
                    chunk = _next_chunk(chunk[-1])

        logger.info(
            "Download batch complete: downloaded=%d failed=%d", downloaded, failed
        )
        return downloaded, failed

    def download_pending_librespot(
        self,
        session: Session,
        per_track_timeout: float = 90.0,
        max_seconds: float = 0.0,
        *,
        deadline: float | None = None,
        max_tracks: int = 0,
    ) -> tuple[int, int]:
        """
        Single-worker librespot pre-sweep: every pending track gets a genuine
        Spotify CDN attempt before the 12-worker batch tries YouTube sources.

        Two-level time control:
          per_track_timeout — max seconds for a single track's librespot attempt.
            stream.read() is blocking, so we run each attempt in a thread and
            join with this timeout.  Prevents one hung connection blocking the sweep.
          max_seconds — total budget for the whole sweep. Stops early so the
            pooled fallback batch can use the remaining pipeline budget.
            Default 0 means: read LIBRESPOT_SWEEP_MAX_SECONDS env (default 7200s).
          deadline — absolute shared pipeline deadline from time.monotonic().
          max_tracks — maximum candidates admitted by this phase; 0 is unlimited.

        Returns:
            (downloaded, failed) counts.
        """
        if max_seconds <= 0:
            max_seconds = float(os.environ.get("LIBRESPOT_SWEEP_MAX_SECONDS", "7200"))
        if not LIBRESPOT_AVAILABLE:
            logger.info("librespot not available; skipping pre-sweep.")
            return 0, 0

        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
        from src.db import get_session

        max_tracks = max(0, int(max_tracks))
        retry_cutoff = _utcnow()
        downloaded = 0
        failed = 0
        sweep_start = time.monotonic()
        admitted = 0
        # Keep the account-wide delay between attempts, including across pages.
        inter_track_sleep = float(os.environ.get("LIBRESPOT_INTER_TRACK_SLEEP", "10"))
        last_attempt_completed_at: float | None = None

        _lib_tiers = [("tier0_librespot", self._tier0_librespot)]

        _lane_cursors = {"priority": 0, "backlog": 0}

        def _next_page(limit: int) -> list[Any]:
            rows = _lane_page(session, _lane_cursors, limit, retry_cutoff, require_spotify_id=True)
            session.commit()
            return rows

        def _librespot_one(track_id: int) -> bool:
            """Download one track via librespot in its OWN session — no cross-thread
            session sharing (mirrors download_pending's worker pattern)."""
            with get_session() as ws:
                t = ws.get(Track, track_id)
                if t is None or t.status != TrackStatus.PENDING.value:
                    return False
                return self.download_track(t, ws, _lib_tiers)

        with ThreadPoolExecutor(max_workers=1) as executor:
            while True:
                if _shutting_down.is_set():
                    logger.warning("Shutdown requested; aborting librespot pre-sweep.")
                    break
                now = time.monotonic()
                if now - sweep_start >= max_seconds or (deadline is not None and now >= deadline):
                    logger.info("librespot pre-sweep time budget reached after %.0fs", now - sweep_start)
                    break
                limit = _PENDING_CHUNK_SIZE
                if max_tracks:
                    limit = min(limit, max_tracks - admitted)
                if limit <= 0:
                    break
                pending = _next_page(limit)
                if not pending:
                    break
                logger.info(
                    "librespot pre-sweep page: %d candidates (per_track=%.0fs)",
                    len(pending), per_track_timeout,
                )
                for track_id, _track_spotify_id, track_title in pending:
                    now = time.monotonic()
                    if _shutting_down.is_set():
                        logger.warning("Shutdown requested; aborting librespot pre-sweep.")
                        break
                    if last_attempt_completed_at is not None and inter_track_sleep > 0:
                        remaining_sleep = inter_track_sleep - (now - last_attempt_completed_at)
                        if remaining_sleep > 0:
                            if (
                                now - sweep_start + remaining_sleep >= max_seconds
                                or (deadline is not None and now + remaining_sleep >= deadline)
                            ):
                                logger.info(
                                    "librespot pre-sweep time budget reached before next track"
                                )
                                break
                            time.sleep(remaining_sleep)
                            now = time.monotonic()
                    if _shutting_down.is_set():
                        logger.warning("Shutdown requested; aborting librespot pre-sweep.")
                        break
                    if now - sweep_start >= max_seconds or (deadline is not None and now >= deadline):
                        logger.info("librespot pre-sweep time budget reached after %.0fs", now - sweep_start)
                        break
                    admitted += 1
                    try:
                        future = executor.submit(_librespot_one, track_id)
                        try:
                            success = future.result(timeout=per_track_timeout)
                        except FuturesTimeout:
                            future.cancel()
                            logger.warning(
                                "librespot per-track timeout (%.0fs) for track %d ('%s')",
                                per_track_timeout, track_id, track_title,
                            )
                            # Tell the worker THIS attempt was killed so its download_track
                            # loop skips recording — the main thread writes the single
                            # authoritative rate_limited row below. Single global is safe:
                            # max_workers=1 means exactly one in-flight librespot attempt.
                            _librespot_kill_event.set()
                            # F3: future.cancel() is a no-op on a worker blocked in a C-level
                            # socket read. Nulling the singleton makes the next read raise
                            # (closed socket) so the hung worker exits; the session rebuilds.
                            librespot_session.reset_session()
                            # Wait briefly for the killed worker to observe the kill and exit
                            # before we record + clear, so it cannot race us into a double row.
                            try:
                                future.result(timeout=_LIBRESPOT_KILL_GRACE_S)
                            except Exception:  # noqa: BLE001 - grace timeout or worker error
                                pass
                            self._record_librespot_timeout(track_id)
                            _librespot_kill_event.clear()
                            success = False
                        if success:
                            downloaded += 1
                        else:
                            failed += 1
                    except Exception as exc:
                        logger.error("librespot sweep error for track %d: %s", track_id, exc, exc_info=True)
                        failed += 1
                    last_attempt_completed_at = time.monotonic()
                    if max_tracks and admitted >= max_tracks:
                        break
                if (
                    len(pending) < limit
                    or admitted >= max_tracks > 0
                    or _shutting_down.is_set()
                    or time.monotonic() - sweep_start >= max_seconds
                    or (deadline is not None and time.monotonic() >= deadline)
                ):
                    break

        elapsed = time.monotonic() - sweep_start
        logger.info(
            "librespot pre-sweep done: downloaded=%d failed=%d elapsed=%.0fs",
            downloaded, failed, elapsed,
        )
        return downloaded, failed

    def download_pending_librespot_pipelined(
        self,
        session: Session,
        per_track_timeout: float = 90.0,
        max_seconds: float = 600.0,
        *,
        deadline: float | None = None,
        max_tracks: int = 0,
        encode_workers: int = 3,
    ) -> tuple[int, int]:
        """Tier0 sweep with encode pipelining (T5.2 follow-up).

        Only the streaming step is serial (one librespot session/account);
        the CPU-bound encode + tag/organise finish runs on a small pool so
        track N+1 streams while track N encodes. The legacy serial sweep
        (download_pending_librespot) remains for daemon/scheduler paths.
        """
        if max_seconds <= 0:
            max_seconds = float(os.environ.get("LIBRESPOT_SWEEP_MAX_SECONDS", "7200"))
        if not LIBRESPOT_AVAILABLE:
            logger.info("librespot not available; skipping pipelined sweep.")
            return 0, 0

        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
        from src.db import get_session

        max_tracks = max(0, int(max_tracks))
        retry_cutoff = _utcnow()
        sweep_start = time.monotonic()
        admitted = 0
        downloaded = 0
        failed = 0
        inter_track_sleep = float(os.environ.get("LIBRESPOT_INTER_TRACK_SLEEP", "10"))
        last_stream_done: float | None = None
        cursors = {"priority": 0, "backlog": 0}
        encode_futures: list[Any] = []

        def _stream_one(track_id: int):
            with get_session() as ws:
                t = ws.get(Track, track_id)
                if t is None or t.status != TrackStatus.PENDING.value:
                    return (None, None, None, None)
                begun = self._begin_download(t, ws)
                if begun is None:
                    return (None, None, None, None)
                owner, heartbeat = begun
                self._fail_tls.fail_reason = None
                ogg_path, reason = self._tier0_stream(t)
                if ogg_path is None:
                    try:
                        if _librespot_kill_event.is_set():
                            return (None, None, None, None)
                        if not _renew_download_claim(ws, track_id, owner):
                            return (None, None, None, None)
                        reason = reason or getattr(self._fail_tls, "fail_reason", None) or te.UNKNOWN_TIER_FAIL
                        self._record_attempt(
                            ws, track_id, "tier0_librespot", error=reason, success=False,
                        )
                        t.attempt_count = (t.attempt_count or 0) + 1
                        t.last_attempt_at = _utcnow()
                        if _lock_current_download_claim(ws, track_id, owner):
                            t.status = TrackStatus.PENDING.value
                            _clear_download_claim(t)
                            ws.flush()
                        return (None, reason, None, None)
                    finally:
                        heartbeat.stop()
                return (ogg_path, None, owner, heartbeat)

        def _encode_and_finish(job) -> bool:
            track_id, ogg_path, owner, heartbeat = job
            try:
                with get_session() as ws:
                    t = ws.get(Track, track_id)
                    if t is None:
                        return False
                    if not _renew_download_claim(ws, track_id, owner):
                        logger.warning(
                            "Track %d claim replaced before encode finish; discarding", track_id,
                        )
                        return False
                    self._fail_tls.fail_reason = None
                    mp3_path = self._tier0_encode(t, ogg_path)
                    if mp3_path is None:
                        reason = getattr(self._fail_tls, "fail_reason", None) or te.FFMPEG_FAIL
                        self._record_attempt(
                            ws, track_id, "tier0_librespot", error=reason, success=False,
                        )
                        t.attempt_count = (t.attempt_count or 0) + 1
                        t.last_attempt_at = _utcnow()
                        if _lock_current_download_claim(ws, track_id, owner):
                            t.status = TrackStatus.PENDING.value
                            _clear_download_claim(t)
                            ws.flush()
                        return False
                    return self._finish_downloaded_file(t, ws, mp3_path, "tier0_librespot", owner)
            except Exception as exc:
                logger.error(
                    "tier0 encode/finish failed for track %d: %s", track_id, exc, exc_info=True,
                )
                return False
            finally:
                if heartbeat is not None:
                    heartbeat.stop()

        encode_executor = ThreadPoolExecutor(
            max_workers=max(1, encode_workers), thread_name_prefix="tier0-encode",
        )
        stream_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tier0-stream")
        try:
            while True:
                if _shutting_down.is_set():
                    logger.warning("Shutdown requested; aborting pipelined sweep.")
                    break
                now = time.monotonic()
                if now - sweep_start >= max_seconds or (deadline is not None and now >= deadline):
                    break
                limit = _PENDING_CHUNK_SIZE
                if max_tracks:
                    limit = min(limit, max_tracks - admitted)
                if limit <= 0:
                    break
                rows = _lane_page(session, cursors, limit, retry_cutoff, require_spotify_id=True)
                session.commit()
                if not rows:
                    break
                stop_after_page = False
                for track_id, _sid, track_title in rows:
                    if _shutting_down.is_set():
                        stop_after_page = True
                        break
                    now = time.monotonic()
                    if last_stream_done is not None and inter_track_sleep > 0:
                        remaining_sleep = inter_track_sleep - (now - last_stream_done)
                        if remaining_sleep > 0:
                            if (
                                now - sweep_start + remaining_sleep >= max_seconds
                                or (deadline is not None and now + remaining_sleep >= deadline)
                            ):
                                stop_after_page = True
                                break
                            time.sleep(remaining_sleep)
                            now = time.monotonic()
                    if now - sweep_start >= max_seconds or (deadline is not None and now >= deadline):
                        stop_after_page = True
                        break
                    admitted += 1
                    try:
                        future = stream_executor.submit(_stream_one, track_id)
                        try:
                            ogg_path, _reason, owner, heartbeat = future.result(timeout=per_track_timeout)
                        except FuturesTimeout:
                            future.cancel()
                            logger.warning(
                                "librespot per-track timeout (%.0fs) for track %d ('%s')",
                                per_track_timeout, track_id, track_title,
                            )
                            _librespot_kill_event.set()
                            librespot_session.reset_session()
                            try:
                                future.result(timeout=_LIBRESPOT_KILL_GRACE_S)
                            except Exception:  # noqa: BLE001 - grace timeout or worker error
                                pass
                            self._record_librespot_timeout(track_id)
                            _librespot_kill_event.clear()
                            failed += 1
                            last_stream_done = time.monotonic()
                            continue
                        last_stream_done = time.monotonic()
                        if ogg_path is None:
                            failed += 1
                        else:
                            encode_futures.append(encode_executor.submit(
                                _encode_and_finish, (track_id, ogg_path, owner, heartbeat),
                            ))
                    except Exception as exc:
                        logger.error("pipelined sweep stream error for track %d: %s", track_id, exc, exc_info=True)
                        failed += 1
                        last_stream_done = time.monotonic()
                    if max_tracks and admitted >= max_tracks:
                        stop_after_page = True
                        break
                if (
                    stop_after_page
                    or len(rows) < limit
                    or admitted >= max_tracks > 0
                    or _shutting_down.is_set()
                    or time.monotonic() - sweep_start >= max_seconds
                    or (deadline is not None and time.monotonic() >= deadline)
                ):
                    break
        finally:
            stream_executor.shutdown(wait=True)
            encode_results = [f.result() for f in encode_futures]
            encode_executor.shutdown(wait=True)
        downloaded += sum(1 for r in encode_results if r)
        failed += sum(1 for r in encode_results if not r)
        logger.info(
            "librespot pipelined sweep done: downloaded=%d failed=%d elapsed=%.0fs",
            downloaded, failed, time.monotonic() - sweep_start,
        )
        return downloaded, failed

    def download_track(self, track: Track, session: Session, tiers_override=None) -> bool:
        """
        Run the tier chain for a single track.

        Records every attempt in download_attempts. On success, updates
        track.status and track.download_method. On exhaustion, marks
        transient provider failures remain pending with a retry time; only
        repeated complete passes with content-level misses become terminal.

        Returns:
            True if the track was successfully downloaded, False otherwise.
        """
        # Audit #33: bind track_id to the logging context for the entire
        # tier chain. Every log line emitted by tagger / organiser / rate
        # limiter / ffmpeg subprocess wrapper inherits the contextvar so
        # `grep "\[42\]" logs/musicstream.log` returns this track's full
        # ingestion timeline.
        from src.logging_context import track_context
        self._fail_tls.youtube_challenged = False
        try:
            with track_context(track.id):
                return self._download_track_inner(track, session, tiers_override)
        finally:
            heartbeat = getattr(_claim_heartbeat_local, "current", None)
            if heartbeat is not None and heartbeat.track_id == track.id:
                heartbeat.stop()
                del _claim_heartbeat_local.current

    def _begin_download(self, track: Track, session: Session):
        """Atomically claim a pending track; return (owner, heartbeat) or None."""
        # Atomic claim (audit #12): convert from "set status; flush" (which
        # any two workers could both win) to a conditional UPDATE that only
        # succeeds if the row is STILL pending. If rowcount==0 another
        # worker beat us — return None so the caller skips it.
        now = _utcnow()
        owner = _claim_owner()
        result = session.execute(
            update(Track)
            .where(
                Track.id == track.id,
                Track.status == TrackStatus.PENDING.value,
                Track.blocked.is_(False),  # §W3 V7: never claim a blocked row
                or_(Track.next_retry_at.is_(None), Track.next_retry_at <= now),
            )
            .values(
                status=TrackStatus.DOWNLOADING.value,
                claimed_at=now,
                heartbeat_at=now,
                claim_owner=owner,
                daemon_run_id=getattr(self, "_daemon_run_id", None),
            )
        )
        if cast(CursorResult, result).rowcount == 0:
            logger.debug(
                "Track %d already claimed by another worker (status changed) — skipping",
                track.id,
            )
            session.rollback()
            return None
        session.commit()
        # Refresh the in-memory ORM object so subsequent reads see DOWNLOADING.
        session.refresh(track)
        heartbeat = _DownloadClaimHeartbeat(track.id, owner)
        _claim_heartbeat_local.current = heartbeat
        heartbeat.start()
        return owner, heartbeat

    def _finish_downloaded_file(self, track, session, path, method_name, owner) -> bool:
        """Record success, tag, organise and finalise a downloaded file."""
        self._record_attempt(
            session, track.id, method_name, error=None, success=True
        )
        download_method = self._resolve_method_label(method_name, path)
        track.download_method = download_method
        track.last_attempt_at = _utcnow()
        session.commit()

        # ── Tag the file (non-fatal: bad tags ≠ bad download) ──────
        try:
            self._tagger.tag_file(path, track, session)
        except TaggingError as tag_exc:
            logger.warning(
                "Tagging failed for track %d ('%s'): %s — proceeding without full tags",
                track.id, track.title, tag_exc,
            )
        except Exception as tag_exc:
            logger.warning(
                "Unexpected tagging error for track %d: %s",
                track.id, tag_exc,
                exc_info=True,
            )

        # ── Move file into media library (fatal: no file = no point) ─
        try:
            # B2: an upgrade_pass requeue still carries the old
            # file. Let the organiser replace it at the same path,
            # and drop it when the new file lands elsewhere (e.g.
            # .mp3 -> .flac) BEFORE the cutoff transcode, or the
            # transcode collides and writes "<name> (2).mp3".
            prior_file_path = track.file_path
            final_path = self._organiser.organise(
                path,
                track,
                session,
                replace_owned=bool(prior_file_path),
                preserve_claim=True,
                claim_owner=owner,
            )
            if prior_file_path and prior_file_path != final_path:
                self._remove_superseded_file(session, track, prior_file_path)

            # §W3 T19/V10: downgrade to QUALITY_CUTOFF after the
            # lossless source is safely filed. Non-fatal on failure.
            try:
                from src.services.transcode import apply_quality_cutoff
                final_path, _ = apply_quality_cutoff(final_path, track, session)
            except Exception as tc_exc:
                logger.warning(
                    "Quality-cutoff step failed for track %d (non-fatal): %s",
                    track.id, tc_exc,
                )

            # D: lyrics only after the cutoff, so the sidecar and
            # embedded text land on the file that is kept.
            try:
                self._lyrics_fetcher().enrich(final_path, track)
            except Exception as ly_exc:  # noqa: BLE001
                logger.warning(
                    "Lyrics step failed for track %d (non-fatal): %s",
                    track.id, ly_exc,
                )

            if not _lock_current_download_claim(session, track.id, owner):
                logger.warning(
                    "Track %d claim was replaced during finalization; "
                    "leaving the new owner's state untouched",
                    track.id,
                )
                return False
            track.status = TrackStatus.DOWNLOADED.value
            _clear_download_claim(track)
            self._record_pipeline_pass(session, track, "success", None)
            session.flush()
            logger.info(
                "Track %d ('%s') delivered via %s → %s",
                track.id, track.title, download_method, final_path,
            )
            return True
        except OrganiserError as org_exc:
            if not _lock_current_download_claim(session, track.id, owner):
                logger.warning(
                    "Track %d claim was replaced after organizer failure; "
                    "leaving the new owner's state untouched",
                    track.id,
                )
                return False
            logger.error(
                "Organiser failed for track %d ('%s'): %s",
                track.id, track.title, org_exc,
            )
            track.status = TrackStatus.FAILED_VALIDATION.value
            _clear_download_claim(track)
            self._record_pipeline_pass(session, track, "validation_failure", str(org_exc)[:240])
            session.flush()
            return False

    def _download_track_inner(self, track: Track, session: Session, tiers_override=None) -> bool:
        begun = self._begin_download(track, session)
        if begun is None:
            return False
        owner, _heartbeat = begun

        # A tier override is a partial provider sweep (currently librespot).
        # Failure in that sweep is not a complete pipeline pass.
        full_tier_chain = tiers_override is None
        if tiers_override is not None:
            tiers = tiers_override
        else:
            tiers = [
                ("tier1_spotiflac",        self._tier1_spotiflac),
                ("tier2_ytdlp_ytm",        self._tier2_ytdlp_ytm),
                ("tier4_ytdlp_youtube",    self._tier4_ytdlp_youtube),
                ("tier5_ytdlp_soundcloud", self._tier5_ytdlp_soundcloud),
            ]

        # Filter out disabled tiers
        if not self._tier1_enabled:
            tiers = [t for t in tiers if t[0] != "tier1_spotiflac"]
        elif (
            tiers_override is None
            and os.environ.get("TIER1_PRIORITY_ONLY", "").lower() in ("1", "true", "yes", "on")
            and not _track_is_priority(session, track.id)
        ):
            # Tier1 (SpotiFLAC) is globally serial and ~93% miss lifetime;
            # backlog tracks skip straight to the faster tiers, priority
            # (liked/playlist) tracks keep the FLAC-first attempt.
            tiers = [t for t in tiers if t[0] != "tier1_spotiflac"]
            logger.debug("Tier1 skipped for backlog track %d (TIER1_PRIORITY_ONLY)", track.id)

        if os.environ.get("ENABLE_TIER4", "true").lower() not in ("1", "true", "yes", "on"):
            if any(t[0] == "tier4_ytdlp_youtube" for t in tiers):
                logger.debug("Tier4 skipped for track %d (ENABLE_TIER4=false)", track.id)
            tiers = [t for t in tiers if t[0] != "tier4_ytdlp_youtube"]

        failure_reasons: list[str] = []
        for method_name, tier_fn in tiers:
            if (
                getattr(self._fail_tls, "youtube_challenged", False)
                and method_name == "tier4_ytdlp_youtube"
            ):
                logger.info(
                    "Skipping %s for track %d after a YouTube bot challenge in this pipeline pass",
                    method_name, track.id,
                )
                continue
            try:
                self._fail_tls.fail_reason = None
                if not _renew_download_claim(session, track.id, owner):
                    logger.warning(
                        "Track %d claim expired before %s; skipping stale worker",
                        track.id, method_name,
                    )
                    return False
                path = tier_fn(track)
                if path:
                    if not _renew_download_claim(session, track.id, owner):
                        logger.warning(
                            "Track %d claim was replaced during %s; discarding stale result",
                            track.id, method_name,
                        )
                        return False
                    return self._finish_downloaded_file(track, session, path, method_name, owner)

                else:
                    # Tier returned None without raising — soft failure, try next tier
                    if _librespot_kill_event.is_set():
                        # Killed by the librespot timeout watchdog — the sweep's main
                        # thread records the authoritative rate_limited row; skip ours
                        # to avoid a double-record (Oracle review, Option B).
                        break
                    if not _renew_download_claim(session, track.id, owner):
                        logger.warning(
                            "Track %d claim was replaced during %s; skipping stale failure",
                            track.id, method_name,
                        )
                        return False
                    logger.info(
                        "Tier %s → no result for track %d ('%s'); trying next tier",
                        method_name, track.id, track.title,
                    )
                    failure_reason = getattr(self._fail_tls, "fail_reason", None) or te.UNKNOWN_TIER_FAIL
                    failure_reasons.append(failure_reason)
                    self._record_attempt(
                        session,
                        track.id,
                        method_name,
                        error=failure_reason,
                        success=False,
                    )
                    track.attempt_count = (track.attempt_count or 0) + 1
                    track.last_attempt_at = _utcnow()
            except Exception as exc:
                # Broad by design (T7 allowlist): any tier failure falls
                # through to the next tier; narrowing here would abort
                # the track on the first provider's exotic error type.
                if not _renew_download_claim(session, track.id, owner):
                    logger.warning(
                        "Track %d claim was replaced during %s; skipping stale failure",
                        track.id, method_name,
                    )
                    return False
                failure_reason = te.CONTENT_MISS if self._is_content_error(exc) else classify_provider_failure(exc)
                failure_reasons.append(failure_reason)
                self._record_attempt(
                    session, track.id, method_name,
                    error=f"{failure_reason}: {str(exc)[:200]}", success=False,
                )
                track.attempt_count = (track.attempt_count or 0) + 1
                track.last_attempt_at = _utcnow()
                logger.warning(
                    "Tier %s failed for track id=%d: %s",
                    method_name,
                    track.id,
                    exc,
                )

        # A failed single-provider sweep (librespot) leaves the row available
        # for pooled providers without counting as a complete pipeline pass.
        if not full_tier_chain:
            if not _lock_current_download_claim(session, track.id, owner):
                logger.warning(
                    "Track %d claim was replaced after librespot; skipping stale release",
                    track.id,
                )
                return False
            track.status = TrackStatus.PENDING.value
            _clear_download_claim(track)
            session.flush()
            return False

        if not _lock_current_download_claim(session, track.id, owner):
            logger.warning(
                "Track %d claim was replaced before pass completion; "
                "leaving the new owner's state untouched",
                track.id,
            )
            return False
        from src.core.tasks import auto_block_if_exhausted  # §W3 T14

        all_content_misses = bool(failure_reasons) and all(
            reason in _CONTENT_FAILURE_REASONS for reason in failure_reasons
        )
        if all_content_misses:
            reason = ";".join(dict.fromkeys(failure_reasons))[:240] or te.CONTENT_MISS
            self._record_pipeline_pass(session, track, "content_miss", reason)
            track.content_failure_passes = (track.content_failure_passes or 0) + 1
            track.transient_failure_passes = 0
            track.next_retry_at = None
            terminal_threshold = _content_failure_threshold()
            if self._should_give_up(session, track.id):
                track.status = TrackStatus.FAILED.value
                _clear_download_claim(track)
                auto_block_if_exhausted(session, track)  # §W3 T14/V7
                session.flush()
                errors_logger.error(
                    "[DOWNLOAD_FAIL] %s | %s | content_passes=%d | last_error=%s",
                    track.title, track.artist, track.content_failure_passes, reason,
                )
                logger.error(
                    "[DOWNLOAD_FAIL] track id=%d '%s' by '%s' — %d complete content-miss passes; marked failed",
                    track.id, track.title, track.artist, track.content_failure_passes,
                )
                return False

            track.status = TrackStatus.PENDING.value
            _clear_download_claim(track)
            auto_block_if_exhausted(session, track)
            session.flush()
            logger.info(
                "Track id=%d '%s' completed content-miss pass %d/%d; retrying next pipeline run",
                track.id, track.title, track.content_failure_passes, terminal_threshold,
            )
            return False

        # Incomplete provider results are retryable and cannot make a track
        # terminal. Exponential per-track backoff prevents hot-looping the same
        # rows while service-level breakers/cooldowns recover.
        reason = next(
            (item for item in failure_reasons if item in _TRANSIENT_FAILURE_REASONS),
            "provider_error",
        )
        self._record_pipeline_pass(session, track, "transient_failure", reason)
        track.transient_failure_passes = (track.transient_failure_passes or 0) + 1
        retry_minutes = _transient_retry_delay_minutes(track.transient_failure_passes)
        track.next_retry_at = _utcnow() + timedelta(minutes=retry_minutes)
        track.status = TrackStatus.PENDING.value
        _clear_download_claim(track)
        session.flush()
        logger.warning(
            "[PIPELINE_RETRY] track id=%d '%s' remains pending after transient provider failure (%s); retry after %d minutes",
            track.id, track.title, reason, retry_minutes,
        )
        return False

    def _record_pipeline_pass(
        self, session: Session, track: Track, outcome: str, error: Optional[str]
    ) -> None:
        """Persist one pass outcome for metrics, diagnosis, and alerting."""
        completed_at = _utcnow()
        self._record_attempt(
            session, track.id, "pipeline_pass", error=error, success=(outcome == "success"),
        )
        run_id = getattr(self, "_daemon_run_id", None)
        if run_id is not None:
            from src.core.tasks import _record_run_track_outcome

            _record_run_track_outcome(
                session,
                run_id,
                track.id,
                "succeeded" if outcome == "success" else "failed",
                outcome,
                error,
            )
        track.last_pipeline_outcome = outcome
        track.last_pipeline_error = error
        track.last_pipeline_pass_at = completed_at
        if outcome == "success":
            track.content_failure_passes = 0
            track.transient_failure_passes = 0
            track.consecutive_failed_passes = 0
            track.next_retry_at = None
        elif outcome == "content_miss":
            track.consecutive_failed_passes = (track.consecutive_failed_passes or 0) + 1
        elif outcome == "transient_failure":
            # A provider outage makes this pass inconclusive and breaks the
            # content-failure streak, but does not terminally fail the track.
            track.consecutive_failed_passes = 0

    # ── Tier 1: SpotiFLAC ─────────────────────────────────────────────────────


    @staticmethod
    def _resolve_method_label(tier_name: str, file_path: str) -> str:
        """
        Map internal tier name + file path to the canonical download_method label.

        Labels per spec:
          spotiflac_qobuz | spotiflac_tidal | spotiflac_amazon |
          spotiflac_deezer | spotiflac_youtube |
          ytdlp_ytm | ytdlp_yt | ytdlp_soundcloud
        """
        if tier_name == "tier1_spotiflac":
            # Service name encoded in filename: {hex}_{service}.ext
            basename = os.path.basename(file_path)
            name_no_ext = os.path.splitext(basename)[0]
            # Split on last underscore to get service
            parts = name_no_ext.rsplit("_", 1)
            service = parts[1] if len(parts) == 2 else "unknown"
            return f"spotiflac_{service}"
        elif tier_name == "tier2_ytdlp_ytm":
            return "ytdlp_ytm"
        elif tier_name == "tier4_ytdlp_youtube":
            return "ytdlp_yt"
        elif tier_name == "tier5_ytdlp_soundcloud":
            return "ytdlp_soundcloud"
        else:
            return tier_name

    # ── Tier 0: librespot (direct Spotify CDN) ───────────────────────────────


    _BAD_TITLE_TOKENS = (
        "lyric", "lyrics", "(audio)", "cover", "remix", "live ", "reaction",
        "review", "tribute", "8d audio", "slowed", "sped up", "nightcore",
        "reverb", "remastered fan", "fan made", "fan-made", "guitar tutorial",
        "piano tutorial", "instrumental", "karaoke", "loop", "1 hour", "10 hours",
        "extended", "ai cover", "type beat",
    )
    _OFFICIAL_TITLE_TOKENS = (
        "official audio", "official video", "official music video", "official",
    )






    def _record_attempt(
        self,
        session: Session,
        track_id: int,
        method: str,
        error: Optional[str],
        success: bool,
    ) -> None:
        """Write a DownloadAttempt row to the download_attempts table."""
        attempt = DownloadAttempt(
            track_id=track_id,
            daemon_run_id=getattr(self, "_daemon_run_id", None),
            attempted_at=_utcnow(),
            method=method,
            error=error,
            success=success,
        )
        session.add(attempt)
        session.flush()

    def _note_fail(self, reason: str) -> None:
        """Record (thread-locally) WHY the current tier is about to return None.

        The tier loop consumes this in the _record_attempt call so
        download_attempts.error holds the real reason (e.g. region_unavailable)
        instead of a placeholder. threading.local keeps the concurrent download
        workers isolated from each other.
        """
        self._fail_tls.fail_reason = reason
        if reason == te.BOT_CHALLENGE:
            self._fail_tls.youtube_challenged = True


    def _remove_superseded_file(self, session: Session, track: Track, old_path: str) -> None:
        """Delete *old_path* after an upgrade filed the track elsewhere.

        Only removes a regular file inside the organiser's media root that no
        other track row claims. Failures are logged, never raised: the new file
        is already committed, so a leftover old file is cosmetic.
        """
        media_root = getattr(self._organiser, "_media_drive", None)
        try:
            if not isinstance(media_root, str) or not os.path.isfile(old_path):
                return
            root = os.path.realpath(media_root)
            if os.path.commonpath([root, os.path.realpath(old_path)]) != root:
                logger.warning("Not removing superseded file outside media root: %r", old_path)
                return
            other_owner = (
                session.query(Track.id)
                .filter(Track.file_path == old_path, Track.id != track.id)
                .first()
            )
            if other_owner is not None:
                return
            os.remove(old_path)
            logger.info("Removed superseded file %r for track %d", old_path, track.id)
        except (OSError, ValueError) as exc:
            logger.warning("Could not remove superseded file %r: %s", old_path, exc)

    # ── Give-up logic ──────────────────────────────────────────────────────────

    def _should_give_up(self, session: Session, track_id: int) -> bool:
        """Return True after the configured number of complete content-miss passes."""
        track = session.get(Track, track_id)
        return track is not None and (track.content_failure_passes or 0) >= _content_failure_threshold()

    # ── Internal helpers ───────────────────────────────────────────────────────











    def __del__(self) -> None:
        # Best-effort cleanup at GC time. __del__ is unreliable so we don't
        # depend on it for correctness — the daemon shutdown hook should
        # call cleanup_temp_cookies() explicitly.
        try:
            self.cleanup_temp_cookies()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _exc_contains_rate_limit(exc: BaseException) -> bool:
        """Walk the full exception chain looking for 429/rate-limit signals.

        Walk the full exception chain — some backends wrap 429s in generic messages,
        so checking __cause__/__context__ catches re-wrapped HTTPErrors.
        """
        seen: set[int] = set()
        current: Optional[BaseException] = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            text = (str(current) + repr(current)).lower()
            if any(x in text for x in ("429", "too many requests", "rate limit", "rate-limit", "ratelimit")):
                return True
            current = current.__cause__ or current.__context__
        return False

    @staticmethod
    def _is_youtube_session_rate_limited(exc: Exception) -> bool:
        """Return True when YouTube has rate-limited the entire session.

        Per-video content errors use _is_content_error; this specifically
        catches the session-level block that makes every subsequent request fail.
        """
        msg = str(exc).lower()
        return "session has been rate-limited" in msg or "rate-limited by youtube" in msg

    @staticmethod
    def _is_youtube_bot_challenge(exc: Exception) -> bool:
        """Return True for YouTube's provider-level bot challenge page."""
        return is_youtube_bot_challenge(exc)

    @staticmethod
    def _is_content_error(exc: Exception) -> bool:
        """
        Returns True when the error is video/content-specific rather than a
        service-level failure.  These must NOT trip the circuit breaker because
        the service itself is healthy — only a specific piece of content failed.
        """
        if is_youtube_bot_challenge(exc):
            return False
        msg = str(exc).lower()
        return any(phrase in msg for phrase in (
            "requested format is not available",
            "private video",
            "video unavailable",
            "this video is not available",
            "has been removed",
            "sign in to confirm your age",
            "age-restricted",
            "requires payment",
            "copyright",
            "geographic restriction",
            "not available in your country",
        ))
