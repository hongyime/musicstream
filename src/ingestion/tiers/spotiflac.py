from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
import inspect
from typing import TYPE_CHECKING, Any, Optional


from src.models import Track
from src.rate_limiter import (
    classify_provider_failure,
    extract_retry_after,
)
from src.ingestion import tier_errors as te
from src.ingestion.tiers.ytdlp import TEMP_DIR
logger = logging.getLogger("src.ingestion.downloader")
errors_logger = logging.getLogger("errors")

if os.environ.get("ENABLE_TIER1", "true").lower() == "true":
    try:
        from SpotiFLAC import SpotiFLAC as _SpotiFLAC
        SPOTIFLAC_AVAILABLE = True
    except Exception as exc:  # noqa: BLE001 - optional dependency can be installed but unusable
        _SpotiFLAC = None
        SPOTIFLAC_AVAILABLE = False
        logger.warning("SpotiFLAC not available; Tier 1 will be skipped: %s", exc)
else:
    _SpotiFLAC = None
    SPOTIFLAC_AVAILABLE = False
    logger.info("SpotiFLAC import skipped because ENABLE_TIER1=false")


if SPOTIFLAC_AVAILABLE:
    logger.info("SpotiFLAC available — Tier 1 active")
    _SPOTIFLAC_PARAMS = set(inspect.signature(_SpotiFLAC).parameters)
else:
    _SPOTIFLAC_PARAMS = set()

# SpotiFLAC serialisation — streaming services return 429 under concurrent load.


_SPOTIFLAC_SEMAPHORE = threading.Semaphore(1)

# Tier1 circuit breaker (owner decision 2026-12-15): after
# TIER1_CIRCUIT_THRESHOLD consecutive provider failures, skip Tier1 for
# TIER1_CIRCUIT_COOLDOWN_S seconds instead of burning ~5-9s per track on a
# dead upstream (Deezer's deezmate mirror returned 429 with 0/1167 successes
# over 6h). Any success resets the counter.
_TIER1_FAILURE_LOCK = threading.Lock()
_TIER1_CONSECUTIVE_FAILURES = 0
_TIER1_CONSECUTIVE_TRIPS = 0
_TIER1_CIRCUIT_OPEN_UNTIL = 0.0


def _tier1_circuit_open() -> bool:
    with _TIER1_FAILURE_LOCK:
        return time.monotonic() < _TIER1_CIRCUIT_OPEN_UNTIL


def _tier1_record_failure() -> None:
    global _TIER1_CONSECUTIVE_FAILURES, _TIER1_CONSECUTIVE_TRIPS, _TIER1_CIRCUIT_OPEN_UNTIL
    threshold = int(os.environ.get("TIER1_CIRCUIT_THRESHOLD", "20"))
    cooldown = float(os.environ.get("TIER1_CIRCUIT_COOLDOWN_S", "1800"))
    long_sleep = float(os.environ.get("TIER1_CIRCUIT_LONG_SLEEP_S", "86400"))
    max_trips = int(os.environ.get("TIER1_CIRCUIT_MAX_TRIPS", "3"))
    with _TIER1_FAILURE_LOCK:
        _TIER1_CONSECUTIVE_FAILURES += 1
        if _TIER1_CONSECUTIVE_FAILURES >= threshold:
            _TIER1_CONSECUTIVE_TRIPS += 1
            if _TIER1_CONSECUTIVE_TRIPS >= max_trips:
                _TIER1_CIRCUIT_OPEN_UNTIL = time.monotonic() + long_sleep
                logger.warning(
                    "Tier1 circuit OPEN (trip %d/%d, no successes): auto-disabled for %.0fs",
                    _TIER1_CONSECUTIVE_TRIPS, max_trips, long_sleep,
                )
            else:
                _TIER1_CIRCUIT_OPEN_UNTIL = time.monotonic() + cooldown
                logger.warning(
                    "Tier1 circuit OPEN after %d consecutive failures (trip %d/%d); skipping for %.0fs",
                    _TIER1_CONSECUTIVE_FAILURES, _TIER1_CONSECUTIVE_TRIPS, max_trips, cooldown,
                )
            _TIER1_CONSECUTIVE_FAILURES = 0


def _tier1_record_success() -> None:
    global _TIER1_CONSECUTIVE_FAILURES, _TIER1_CONSECUTIVE_TRIPS
    with _TIER1_FAILURE_LOCK:
        _TIER1_CONSECUTIVE_FAILURES = 0
        _TIER1_CONSECUTIVE_TRIPS = 0

# Librespot serialisation — single Spotify streaming session per account, parallel
# stream loads cause 90s timeouts and circuit-breaker trips. Force strictly serial
# librespot use across all workers; other tiers (SpotiFLAC, yt-dlp) stay
# parallel so the worker pool isn't bottlenecked when librespot is skipped.


class SpotiFLACTierMixin:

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
    def _tier1_spotiflac(self, track: Track) -> Optional[str]:
        """
        Attempt FLAC download via SpotiFLAC.
        Tries services in order: tidal, amazon, deezer, youtube.
        Returns the path to the downloaded FLAC file, or None on failure.
        """
        if not SPOTIFLAC_AVAILABLE:
            self._note_fail(te.NOT_AVAILABLE)
            return None

        if not track.spotify_id:
            logger.debug("Tier 1 skipped for track %d: no spotify_id (LB-only track)", track.id)
            self._note_fail(te.NO_SOURCE_ID)
            return None

        if _tier1_circuit_open():
            logger.debug("Tier1 circuit open; skipping track %d", track.id)
            self._note_fail(te.THROTTLE_SKIP)
            return None

        permit = self._provider_limiter_instance().acquire("spotiflac")
        if permit is None:
            self._note_fail(te.THROTTLE_SKIP)
            return None

        # SpotiFLAC needs a Spotify track URL, not a URI
        spotify_url = f"https://open.spotify.com/track/{track.spotify_id}"
        out_dir = os.path.join(TEMP_DIR, f"spotiflac_{uuid.uuid4().hex}")
        os.makedirs(out_dir, exist_ok=True)

        services = list(self._spotiflac_services)
        had_provider_error = False

        try:
            with _SPOTIFLAC_SEMAPHORE:
                # Iterate services manually to detect which one succeeds
                for service in services:
                    try:
                        kwargs: dict[str, Any] = {
                            "url": spotify_url,
                            "output_dir": out_dir,
                            "services": [service],
                        }
                        if "quality" in _SPOTIFLAC_PARAMS:
                            kwargs["quality"] = "LOSSLESS"
                        if "log_level" in _SPOTIFLAC_PARAMS:
                            kwargs["log_level"] = logging.WARNING

                        _SpotiFLAC(**kwargs)

                        # Find the downloaded file
                        for root, _, files in os.walk(out_dir):
                            for fname in files:
                                if fname.endswith((".flac", ".m4a", ".mp3")):
                                    found = os.path.join(root, fname)
                                    if os.path.getsize(found) > 0:
                                        # Labeled path: {uuid}_{service}.ext
                                        ext = os.path.splitext(fname)[1]
                                        labeled = os.path.join(TEMP_DIR, f"{uuid.uuid4().hex}_{service}{ext}")
                                        os.rename(found, labeled)
                                        if permit is not None:
                                            self._provider_limiter_instance().complete(permit, success=True)
                                        permit = None
                                        _tier1_record_success()
                                        return labeled
                    except Exception as exc:
                        had_provider_error = True
                        logger.debug("SpotiFLAC service=%s failed for track %d: %s", service, track.id, exc)
                        continue

            if permit is not None:
                self._provider_limiter_instance().complete(
                    permit, success=False,
                    failure_reason="provider_error" if had_provider_error else te.NO_CANDIDATES,
                )
            permit = None
            self._note_fail("provider_error" if had_provider_error else te.NO_CANDIDATES)
            _tier1_record_failure()
            return None

        except Exception as exc:
            if permit is not None:
                self._provider_limiter_instance().complete(
                    permit, success=False, failure_reason=classify_provider_failure(exc),
                    retry_after_s=extract_retry_after(exc),
                )
            permit = None
            logger.debug("SpotiFLAC failed for track %d: %s", track.id, exc)
            self._note_fail(classify_provider_failure(exc))
            _tier1_record_failure()
            return None
        finally:
            if permit is not None:
                self._provider_limiter_instance().complete(
                    permit, success=False, failure_reason="operation_aborted",
                )
            # Always remove the per-call temp dir; success path already moved
            # the labeled file out to TEMP_DIR root, so this only cleans the
            # working directory and any leftover partials.
            shutil.rmtree(out_dir, ignore_errors=True)
