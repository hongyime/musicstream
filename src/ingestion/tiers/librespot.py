from __future__ import annotations

import logging
import os
import shutil
import uuid
from typing import TYPE_CHECKING, Any, Optional


from src.models import Track, TrackStatus
from src.rate_limiter import (
    classify_provider_failure,
    extract_retry_after,
)
from src.ingestion import tier_errors as te
from src.ingestion import librespot_session
from src.ingestion.claims import (
    _active_claim_owner,
    _clear_download_claim,
    _lock_current_download_claim,
    _utcnow,
)
from src.ingestion.librespot_session import (
    LIBRESPOT_AVAILABLE,
    _LIBRESPOT_SEMAPHORE,
    _get_librespot_session,
)
from src.ingestion.tiers.ytdlp import TEMP_DIR
logger = logging.getLogger("src.ingestion.downloader")
errors_logger = logging.getLogger("errors")

class LibrespotTierMixin:

    if TYPE_CHECKING:
        _daemon_run_id: Optional[int]
        _tier1_enabled: bool
        _spotiflac_services: list[str]
        _provider_limiter: Any
        _tmp_cookie_files: set[str]
        _cookie_snapshot_lock: Any
        _cookie_snapshot_sources: dict[str, tuple[str, int, int, int, int]]
        _stale_cookie_sources: dict[str, tuple[str, int, int, int, int]]
        _tagger: Any
        _organiser: Any
        _fail_tls: Any
        _BAD_TITLE_TOKENS: Any
        _OFFICIAL_TITLE_TOKENS: Any

        def _note_fail(self, reason: Any) -> None: ...
        def _record_attempt(self, *args: Any, **kwargs: Any) -> None: ...
        def _provider_limiter_instance(self) -> Any: ...
        def _is_content_error(self, *args: Any) -> bool: ...
        def _is_youtube_session_rate_limited(self, *args: Any) -> bool: ...
    def _tier0_librespot(self, track: Track) -> Optional[str]:
        """
        Download directly from Spotify's CDN via librespot.
        Streams OGG Vorbis (320kbps equivalent) and converts to MP3 320k via FFmpeg.
        Requires SPOTIFY_USERNAME + SPOTIFY_PASSWORD on first run only; subsequent
        runs use the stored credential blob at LIBRESPOT_CREDENTIALS_FILE.
        Returns temp MP3 path or None.
        """
        if not LIBRESPOT_AVAILABLE:
            self._note_fail(te.NOT_AVAILABLE)
            return None

        if not track.spotify_id:
            logger.debug("Tier 0 skipped for track %d: no spotify_id", track.id)
            self._note_fail(te.NO_SOURCE_ID)
            return None

        # F4: pre-filter tracks that librespot consistently can't fetch.
        # Upstream issue #318 (RuntimeError: Cannot get alternative track) fires
        # 100% of the time on tracks that Spotify has no playable variant for in
        # the account's region/format — most commonly album skits, podcast
        # interludes, and similar non-music content.  Empirically (musicstream
        # log 2026-05-26): every "Skit"-titled track failed this way.  Skip them
        # at the top so they don't burn a librespot attempt + 30-min cooldown
        # quota.  Tier 2/4 (yt-dlp) can still find them on YouTube.
        # Override with LIBRESPOT_FILTER_UNPLAYABLE=false for tests.
        _filter_unplayable = os.environ.get("LIBRESPOT_FILTER_UNPLAYABLE", "true").lower() == "true"
        if _filter_unplayable and track.title:
            _title_lower = track.title.lower()
            # Only trigger on whole-word matches — "intronaut" should NOT match "intro".
            import re as _re
            _unplayable_patterns = (r"\bskit\b", r"\binterlude\b")
            if any(_re.search(p, _title_lower) for p in _unplayable_patterns):
                logger.info(
                    "Tier 0 pre-skip for track %d ('%s'): title matches non-music heuristic",
                    track.id, track.title,
                )
                self._note_fail(te.NONMUSIC_SKIP)
                return None

        out_dir: Optional[str] = None
        streaming_permit = self._provider_limiter_instance().acquire(
            "spotify_streaming", enforce=False,
        )
        assert streaming_permit is not None
        try:
            _librespot_auth_ok = False
            with _LIBRESPOT_SEMAPHORE:
                session = _get_librespot_session()
                _librespot_auth_ok = True
                if (librespot_session._TrackId is None or librespot_session._VorbisQuality is None
                        or librespot_session._AudioQuality is None):
                    raise RuntimeError("librespot classes unavailable after session init")

                track_id = librespot_session._TrackId.from_uri(track.spotify_uri)
                stream = session.content_feeder().load(
                    track_id,
                    librespot_session._VorbisQuality(librespot_session._AudioQuality.VERY_HIGH),
                    False,
                    None,
                )

                # Write OGG Vorbis to temp file
                out_dir = os.path.join(TEMP_DIR, f"librespot_{track.id}_{uuid.uuid4().hex[:8]}")
                os.makedirs(out_dir, exist_ok=True)
                ogg_path = os.path.join(out_dir, f"{uuid.uuid4().hex}.ogg")

                with open(ogg_path, "wb") as fh:
                    while True:
                        chunk = stream.input_stream.stream().read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)

                if not os.path.exists(ogg_path) or os.path.getsize(ogg_path) < 1024:
                    self._provider_limiter_instance().complete(
                        streaming_permit, success=False, failure_reason=te.EMPTY_STREAM,
                    )
                    streaming_permit = None
                    logger.warning("librespot: empty stream for track %d ('%s')", track.id, track.title)
                    self._note_fail(te.EMPTY_STREAM)
                    return None

            self._provider_limiter_instance().complete(streaming_permit, success=True)
            streaming_permit = None

            # FFmpeg conversion is CPU-bound, not librespot-session-bound — release
            # the semaphore here so the next worker can start streaming while this
            # one transcodes.
            # Convert OGG → MP3 320k
            mp3_in_workdir = ogg_path.replace(".ogg", ".mp3")
            import subprocess as _sp
            ffmpeg_result = _sp.run(
                [
                    "ffmpeg", "-i", ogg_path,
                    "-codec:a", "libmp3lame", "-b:a", "320k",
                    "-y", "-loglevel", "error",
                    mp3_in_workdir,
                ],
                capture_output=True,
                timeout=120,
            )
            try:
                os.remove(ogg_path)
            except OSError:
                pass

            mp3_size = os.path.getsize(mp3_in_workdir) if os.path.exists(mp3_in_workdir) else 0
            if ffmpeg_result.returncode != 0 or mp3_size < 10_240:
                logger.warning(
                    "librespot: ffmpeg conversion failed for track %d (size=%d): %s",
                    track.id, mp3_size, ffmpeg_result.stderr.decode(errors="replace")[:200],
                )
                self._note_fail(te.FFMPEG_FAIL)
                return None

            # Promote MP3 OUT of the per-call workdir so the workdir can be
            # cleaned in the finally block. Caller will move/rename this path
            # again in the organiser stage.
            mp3_path = os.path.join(TEMP_DIR, f"librespot_{uuid.uuid4().hex}.mp3")
            shutil.move(mp3_in_workdir, mp3_path)

            logger.info("librespot: track %d ('%s') downloaded OK", track.id, track.title)
            return mp3_path

        except Exception as exc:
            if streaming_permit is not None:
                self._provider_limiter_instance().complete(
                    streaming_permit, success=False,
                    failure_reason=classify_provider_failure(exc),
                    retry_after_s=extract_retry_after(exc),
                )
                streaming_permit = None
            # Distinguish between (a) genuine librespot/auth failures and (b)
            # "Cannot get alternative track" — a benign upstream-issue-#318
            # signal that THIS specific track has no playable variant for our
            # account/region. Treating (b) as a regular failure poisons the
            # circuit breaker (5 in a row → 30 min cooldown that locks tier 0
            # for unrelated tracks) and floods the log with WARNINGs that
            # aren't actually actionable. The track will cascade to tiers 1-5
            # cleanly the same way our F4 pre-skip path handles it.
            exc_str = str(exc).lower()
            is_unavailable = "librespot unavailable" in exc_str
            is_alt_track_signal = "cannot get alternative track" in exc_str
            is_auth_failure = not _librespot_auth_ok or any(
                kw in exc_str for kw in ("auth", "credential", "login", "token", "unauthorized", "403", "invalid")
            )

            if is_unavailable:
                self._note_fail(te.NOT_AVAILABLE)
                return None

            if is_alt_track_signal:
                # Log at INFO and DO NOT count against the circuit breaker.
                # We DO still log it — operators want visibility into how many
                # tracks are hitting this so they can correlate with Spotify
                # catalogue changes — just not at WARN/ERROR severity.
                logger.info(
                    "librespot: no playable variant for track %d ('%s') — cascading to next tier",
                    track.id, track.title,
                )
                self._note_fail(te.REGION_UNAVAIL)
                return None

            logger.warning("librespot failed for track %d ('%s'): %s", track.id, track.title, exc)
            # Only invalidate the session on auth failures or explicit auth signals.
            # Transient stream errors (IOError, empty chunk, decode error) don't
            # mean the session is dead — nuking it on every blip forces expensive
            # full re-auth on the next call.
            if is_auth_failure:
                librespot_session.reset_session()
            self._note_fail(te.AUTH_FAILURE if is_auth_failure else te.STREAM_ERROR)
            return None
        finally:
            if streaming_permit is not None:
                self._provider_limiter_instance().complete(
                    streaming_permit, success=False, failure_reason="operation_aborted",
                )
            # Always remove the per-call workdir. Success path already moved
            # the MP3 out of it; failure path leaves nothing worth keeping.
            if out_dir is not None:
                shutil.rmtree(out_dir, ignore_errors=True)

    # ── Tier 2: yt-dlp + ytmusicapi ───────────────────────────────────────────


    def _record_librespot_timeout(self, track_id: int) -> None:
        """Record a librespot per-track timeout as a rate_limited attempt.

        Timeouts are the symptom of Spotify per-account rate limiting (a hung
        C-level stream.read until the 90s watchdog fires). The worker's session
        is racy to write from here, so we use an INDEPENDENT session that never
        touches it (Oracle review). attempt_count is bumped for tier-attempt
        accounting; this may rarely double-count if the worker's own
        _record_attempt commits before the sweep closes its session - accepted,
        since a systematic undercount on timeouts is worse than a rare overcount.
        """
        from src.db import get_session
        owner = _active_claim_owner(track_id)
        if owner is None:
            logger.warning(
                "Could not record librespot timeout for track %d: no active claim owner",
                track_id,
            )
            return
        try:
            with get_session() as rec:
                if not _lock_current_download_claim(rec, track_id, owner):
                    logger.warning(
                        "Could not record librespot timeout for track %d: claim owner changed",
                        track_id,
                    )
                    return
                self._record_attempt(
                    rec, track_id, "tier0_librespot",
                    error=te.RATE_LIMITED, success=False,
                )
                rt = rec.get(Track, track_id)
                if rt is not None:
                    rt.attempt_count = (rt.attempt_count or 0) + 1
                    rt.last_attempt_at = _utcnow()
                    if rt.status == TrackStatus.DOWNLOADING.value and rt.file_path is None:
                        rt.status = TrackStatus.PENDING.value
                        _clear_download_claim(rt)
        except Exception as exc:  # noqa: BLE001 - recording failure is surfaced to logs
            logger.error(
                "Could not record librespot timeout attempt for %d: %s",
                track_id, exc, exc_info=True,
            )
