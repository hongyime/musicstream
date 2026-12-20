from __future__ import annotations

import logging
import os
import threading
from typing import Optional


logger = logging.getLogger("src.ingestion.downloader")
errors_logger = logging.getLogger("errors")

LIBRESPOT_AVAILABLE = os.environ.get("ENABLE_TIER0", "true").lower() in ("1", "true", "yes", "on")


_LibrespotSession = None


_TrackId = None


_VorbisQuality = None


_AudioQuality = None


_librespot_import_checked = False


_librespot_import_error: Optional[str] = None

# Module-level librespot session singleton (created once, reused across all workers)


_librespot_session: Optional[object] = None


_librespot_session_lock = threading.Lock()


# ── SpotiFLAC optional import (Tier 1: Lossless from other services) ──────────


_LIBRESPOT_SEMAPHORE = threading.Semaphore(1)

# Single-flight kill signal for the librespot pre-sweep timeout watchdog: set by
# the sweep's main thread right before it nulls the streaming session to unblock a
# hung read, and checked by download_track's loop so the killed worker does NOT also
# record an attempt (the main thread writes the authoritative rate_limited row).
# Safe as one global because the sweep is max_workers=1 — exactly one in-flight attempt.


_librespot_kill_event = threading.Event()


_LIBRESPOT_KILL_GRACE_S = 30.0  # max wait for a killed worker to observe + exit


def _get_librespot_session():
    """Return the shared librespot Session, creating it on first call."""
    global _librespot_session
    if not _ensure_librespot_available():
        raise RuntimeError(f"librespot unavailable: {_librespot_import_error or 'disabled'}")
    if _librespot_session is not None:
        return _librespot_session
    with _librespot_session_lock:
        if _librespot_session is not None:
            return _librespot_session
        cred_file = os.environ.get("LIBRESPOT_CREDENTIALS_FILE", "/app/data/librespot_credentials.json")
        username = os.environ.get("SPOTIFY_USERNAME", "").strip()
        password = os.environ.get("SPOTIFY_PASSWORD", "").strip()
        # Ensure credential file directory exists inside container
        import pathlib as _pl
        _pl.Path(cred_file).parent.mkdir(parents=True, exist_ok=True)
        conf = _LibrespotSession.Configuration.Builder() \
            .set_stored_credential_file(cred_file) \
            .build()
        # Try stored credentials first (no password needed after first auth)
        cred_exists = _pl.Path(cred_file).exists() and _pl.Path(cred_file).stat().st_size > 10
        if cred_exists:
            try:
                _librespot_session = _LibrespotSession.Builder(conf).stored_file().create()
                logger.info("librespot: authenticated from stored credential file")
                return _librespot_session
            except Exception as exc:
                logger.warning("librespot: stored credential failed (%s), trying password", exc)
        if not username or not password:
            raise RuntimeError("SPOTIFY_USERNAME/PASSWORD not set and no valid credential file at " + cred_file)
        _librespot_session = _LibrespotSession.Builder(conf).user_pass(username, password).create()
        logger.info("librespot: authenticated with username/password → credentials saved to %s", cred_file)
        return _librespot_session


def _ensure_librespot_available() -> bool:
    """Import librespot lazily so daemon startup does not block on Tier 0."""
    global LIBRESPOT_AVAILABLE
    global _AudioQuality, _LibrespotSession, _TrackId, _VorbisQuality
    global _librespot_import_checked, _librespot_import_error

    if not LIBRESPOT_AVAILABLE:
        return False
    if _librespot_import_checked:
        return _librespot_import_error is None

    _librespot_import_checked = True
    # librespot's generated _pb2 modules predate protobuf 4; on the patched
    # protobuf they only load on the pure-Python backend. Must be set before
    # google.protobuf is first imported (only librespot imports it).
    os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")
    try:
        from librespot.core import Session as LibrespotSession
        from librespot.metadata import TrackId as TrackId
        from librespot.audio.decoders import (
            VorbisOnlyAudioQuality as VorbisQuality,
            AudioQuality as AudioQuality,
        )
    except Exception as exc:  # noqa: BLE001 - optional dependency can be installed but unusable
        LIBRESPOT_AVAILABLE = False
        _librespot_import_error = str(exc)
        logger.warning("librespot not available; Tier 0 skipped: %s", exc)
        return False

    _LibrespotSession = LibrespotSession
    _TrackId = TrackId
    _VorbisQuality = VorbisQuality
    _AudioQuality = AudioQuality
    _librespot_import_error = None
    logger.info("librespot available — Tier 0 active")
    return True


# ── ytmusicapi optional import ─────────────────────────────────────────────────


def open_track_stream(session, spotify_uri):
    """Open a librespot audio stream for a Spotify URI.

    Single seam for the lazily imported classes so tests can inject a fake
    stream instead of the real network path.
    """
    if _TrackId is None or _VorbisQuality is None or _AudioQuality is None:
        raise RuntimeError("librespot classes unavailable after session init")
    track_id = _TrackId.from_uri(spotify_uri)
    return session.content_feeder().load(
        track_id,
        _VorbisQuality(_AudioQuality.VERY_HIGH),
        False,
        None,
    )


def reset_session() -> None:
    """Drop the singleton streaming session (timeout/auth invalidation)."""
    global _librespot_session
    old, _librespot_session = _librespot_session, None
    try:
        if old is not None and hasattr(old, "close"):
            old.close()
    except Exception as exc:  # noqa: BLE001 - close is best-effort
        logger.debug("librespot session close failed: %s", exc)
