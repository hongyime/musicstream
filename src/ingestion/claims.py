from __future__ import annotations

import logging
import os
import socket
import threading
import uuid
from datetime import datetime, timezone
from typing import cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from src.models import Track, TrackStatus
logger = logging.getLogger("src.ingestion.downloader")
errors_logger = logging.getLogger("errors")

_shutting_down = threading.Event()


_CLAIM_HEARTBEAT_INTERVAL_S = 60.0


_claim_heartbeat_local = threading.local()


_active_claim_owners: dict[int, str] = {}


_active_claim_owners_lock = threading.Lock()


def is_shutting_down() -> bool:
    return _shutting_down.is_set()


def request_shutdown() -> None:
    """Signal all download sweeps to stop picking up new tracks (P0-2)."""
    _shutting_down.set()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _claim_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{threading.get_ident()}:{uuid.uuid4().hex}"


def _clear_download_claim(track: Track) -> None:
    track.claimed_at = None
    track.heartbeat_at = None
    track.claim_owner = None
    track.daemon_run_id = None


def _renew_download_claim(session: Session, track_id: int, owner: str) -> bool:
    """Renew a claim only while this worker still owns the downloading row."""
    now = _utcnow()
    with session.no_autoflush:
        result = session.execute(
            update(Track)
            .where(
                Track.id == track_id,
                Track.status == TrackStatus.DOWNLOADING.value,
                Track.claim_owner == owner,
            )
            .values(heartbeat_at=now)
            .execution_options(synchronize_session=False)
        )
    if cast(CursorResult, result).rowcount != 1:
        session.rollback()
        return False
    session.commit()
    return True


def _lock_current_download_claim(
    session: Session, track_id: int, owner: str,
) -> bool:
    """Lock the claim row until the caller commits its fenced state changes."""
    with session.no_autoflush:
        current_owner = session.execute(
            select(Track.claim_owner)
            .where(Track.id == track_id)
            .with_for_update()
        ).scalar_one_or_none()
    if current_owner != owner:
        session.rollback()
        return False
    return True


class _DownloadClaimHeartbeat:
    def __init__(self, track_id: int, owner: str) -> None:
        self.track_id = track_id
        self.owner = owner
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"claim-heartbeat-{track_id}",
            daemon=True,
        )

    def start(self) -> None:
        with _active_claim_owners_lock:
            _active_claim_owners[self.track_id] = self.owner
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        with _active_claim_owners_lock:
            if _active_claim_owners.get(self.track_id) == self.owner:
                _active_claim_owners.pop(self.track_id, None)
        if self._thread.is_alive():
            logger.error(
                "Claim heartbeat thread did not stop for track %d", self.track_id,
            )

    def _run(self) -> None:
        from src.db import get_session

        while not self._stop.wait(_CLAIM_HEARTBEAT_INTERVAL_S):
            try:
                with get_session() as session:
                    if not _renew_download_claim(session, self.track_id, self.owner):
                        logger.warning(
                            "Download claim lost for track %d; stopping heartbeat",
                            self.track_id,
                        )
                        return
            except Exception as exc:
                logger.error(
                    "Could not renew download claim for track %d: %s",
                    self.track_id, exc, exc_info=True,
                )


def _active_claim_owner(track_id: int) -> str | None:
    with _active_claim_owners_lock:
        return _active_claim_owners.get(track_id)
