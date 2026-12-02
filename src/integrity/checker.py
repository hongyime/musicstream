"""
musicstream/integrity/checker.py — File integrity check

Scans every track with status='downloaded' and a non-null file_path against
the filesystem and the stored SHA-256 hash.  Tracks whose files are missing
or whose hashes no longer match are reset to status='pending' so they re-enter
the download pipeline on the next run.

Log format (written to errors.log):
    [FILE_MISSING]  title | artist | expected_path
    [FILE_CORRUPT]  title | artist | path | expected={h1} | got={h2}
"""

from __future__ import annotations

import dataclasses
import logging
import os
from datetime import datetime, timezone
from typing import Iterator, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from src.models import Track, TrackStatus
from src.utils import compute_sha256

logger = logging.getLogger(__name__)

# Dedicated errors logger — matches the RotatingFileHandler configured in daemon.py
errors_logger = logging.getLogger("musicstream.errors")
COMMIT_BATCH_SIZE = 500


@dataclasses.dataclass
class IntegrityResult:
    """Counts returned by :meth:`IntegrityChecker.run`."""

    missing: int = 0
    corrupt: int = 0
    ok: int = 0
    total_checked: int = 0
    no_method: int = 0
    skipped: int = 0   # §W3 V7: blocked tracks seen but left untouched


class IntegrityChecker:
    """
    Verifies that every downloaded track still exists on disk and that its
    SHA-256 hash matches the value stored in the database.

    Tracks that fail either check are reset to ``status='pending'`` so they
    re-enter the download pipeline automatically.
    """

    def run(
        self,
        session: Session,
        *,
        max_tracks: Optional[int] = None,
        full_hash: bool = False,
    ) -> IntegrityResult:
        """
        Verify downloaded tracks, stalest first.

        Rows are taken in ``last_checked_at`` order (never-checked first, then
        oldest, ties by id) among those not yet checked in *this* run, so a
        bounded run (``max_tracks``) resumes where the previous one stopped and
        a full run never revisits a row across its batch commits.

        With ``INTEGRITY_STAT_ASSISTED=true`` a file whose size equals
        ``file_size_bytes`` and whose mtime predates its last successful check
        is counted ok without re-hashing; ``full_hash=True`` forces hashing.

        For each track:

        1. Check the file exists on disk.
           - If missing: reset ``status='pending'``, clear ``file_path`` and
             ``file_sha256``, log ``[FILE_MISSING]`` to errors.log.
        2. Compute the SHA-256 of the file and compare with ``file_sha256``.
           - If mismatch: log ``[FILE_CORRUPT]`` to errors.log, reset
             ``status='pending'``, clear ``file_path`` and ``file_sha256``.
        3. Update ``last_checked_at`` on every checked track regardless of
           the outcome.

        Parameters
        ----------
        session:
            Active SQLAlchemy session. Completed 500-track batches are
            committed immediately; the caller rolls back on an exception.

        Returns
        -------
        IntegrityResult
            Counts of missing, corrupt, ok, and total_checked tracks.
        """
        result = IntegrityResult()
        now = datetime.now(timezone.utc)
        stat_assisted = not full_hash and os.environ.get(
            "INTEGRITY_STAT_ASSISTED", "false"
        ).lower() in ("1", "true", "yes", "on")

        # §W3 T13/V7: blocked tracks are inert — counted, never touched.
        result.skipped = (
            session.query(Track)
            .filter(
                Track.status == TrackStatus.DOWNLOADED.value,
                Track.file_path.isnot(None),
                Track.blocked.is_(True),
            )
            .count()
        )
        result.total_checked = result.skipped

        tracks = self._tracks_in_batches(session, now, max_tracks)

        for track in tracks:
            result.total_checked += 1

            file_path: str = track.file_path  # type: ignore[assignment]  # filtered above

            # ── 1. Existence check ─────────────────────────────────────────────
            try:
                st = os.stat(file_path)
                exists = os.path.isfile(file_path)
            except (OSError, TypeError):
                exists = False

            if not exists:
                errors_logger.error(
                    "[FILE_MISSING]  %s | %s | %s",
                    track.title,
                    track.artist,
                    file_path,
                )
                logger.warning(
                    "File missing for track %d (%r by %r): %r",
                    track.id,
                    track.title,
                    track.artist,
                    file_path,
                )
                track.status = TrackStatus.PENDING.value
                track.file_path = None
                track.file_sha256 = None
                track.last_checked_at = now
                session.add(track)
                result.missing += 1
                continue

            if stat_assisted and self._unchanged_since_check(track, st):
                track.last_checked_at = now
                session.add(track)
                result.ok += 1
                continue

            # ── 2. Hash check ──────────────────────────────────────────────────
            try:
                actual_hash = compute_sha256(file_path)
            except OSError as exc:
                # Treat unreadable file the same as missing
                errors_logger.error(
                    "[FILE_MISSING]  %s | %s | %s",
                    track.title,
                    track.artist,
                    file_path,
                )
                logger.warning(
                    "Cannot read file for track %d (%r): %s",
                    track.id,
                    track.title,
                    exc,
                )
                track.status = TrackStatus.PENDING.value
                track.file_path = None
                track.file_sha256 = None
                track.last_checked_at = now
                session.add(track)
                result.missing += 1
                continue

            expected_hash = track.file_sha256 or ""

            if actual_hash != expected_hash:
                if not expected_hash:
                    # No hash stored yet — update it rather than resetting
                    logger.info(
                        "No stored hash for track %d (%r) — recording hash now",
                        track.id, track.title,
                    )
                    track.file_sha256 = actual_hash
                    track.last_checked_at = now
                    session.add(track)
                    result.ok += 1
                    continue

                # Hash mismatch: TREAT AS CORRUPTION.
                #
                # Previously this branch silently overwrote the stored hash and
                # counted the file as OK, on the theory that legitimate retags
                # change the hash. That theory is wrong here: the tagger writes
                # the hash AFTER tagging finishes (organiser/tagger handshake),
                # so the integrity checker should never see a legitimate-retag
                # mismatch. Anything that hits this branch is bit-rot, partial
                # write from a SIGKILL'd tagger, or tampering — none of which
                # we want to silently accept.
                #
                # We do NOT overwrite track.file_sha256: the original hash is
                # forensic evidence. We mark the track failed so it re-enters
                # the download queue on the next pass. Operators who know a
                # legitimate retag happened can manually clear file_sha256 to
                # force a re-record on the next integrity run (the
                # "no stored hash yet" branch above handles that case).
                errors_logger.error(
                    "[FILE_CORRUPT]  %s | %s | %s | expected=%s | got=%s",
                    track.title,
                    track.artist,
                    file_path,
                    expected_hash,
                    actual_hash,
                )
                logger.error(
                    "Hash mismatch on track %d (%r by %r): expected=%s… got=%s… "
                    "— marking corrupt, will re-download",
                    track.id,
                    track.title,
                    track.artist,
                    expected_hash[:12],
                    actual_hash[:12],
                )
                # Do NOT mutate file_sha256 — keep original for forensics.
                track.status = "pending"
                try:
                    os.remove(file_path)
                except OSError as exc:
                    logger.warning("Could not remove corrupt file for track %d: %s", track.id, exc)
                track.file_path = None
                track.last_checked_at = now
                session.add(track)
                result.corrupt += 1
                continue

            # ── 3. All good ────────────────────────────────────────────────────
            track.last_checked_at = now
            session.add(track)
            result.ok += 1

        # P1-2: downloaded-without-method invariant. download_method records
        # which tier delivered the file; a downloaded row missing it means
        # unauditable provenance (cannot re-fetch by source if a tier ships
        # bad files). Observability only — we do NOT reset these rows (the
        # file is present and valid); we surface the count loudly.
        from sqlalchemy import or_
        result.no_method = (
            session.query(Track)
            .filter(
                Track.status == TrackStatus.DOWNLOADED.value,
                or_(Track.download_method.is_(None), Track.download_method == ""),
            )
            .count()
        )
        if result.no_method:
            errors_logger.error(
                "[NO_METHOD] %d downloaded track(s) have NULL/empty download_method "
                "(unauditable provenance — run the download_method backfill)",
                result.no_method,
            )

        logger.info(
            "Integrity check complete: total=%d ok=%d missing=%d corrupt=%d no_method=%d skipped_blocked=%d",
            result.total_checked,
            result.ok,
            result.missing,
            result.corrupt,
            result.no_method,
            result.skipped,
        )

        # §W3 T17: immediate alert when corruption/missing files are found.
        if result.missing or result.corrupt:
            try:
                from src.services.notify import notify_failure
                notify_failure(
                    "Library integrity problems detected",
                    detail=f"missing={result.missing} corrupt={result.corrupt}",
                )
            except Exception as exc:
                logger.debug("integrity webhook skipped: %s", exc)
        return result

    @staticmethod
    def _unchanged_since_check(track: Track, st: os.stat_result) -> bool:
        """Size matches the record and the file was not modified after the
        last check that passed (the row is still DOWNLOADED, so it passed)."""
        if not track.last_checked_at or not track.file_sha256:
            return False
        if track.file_size_bytes is None or st.st_size != track.file_size_bytes:
            return False
        checked = track.last_checked_at
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        return st.st_mtime_ns < int(checked.timestamp() * 1_000_000_000)

    @staticmethod
    def _tracks_in_batches(
        session: Session, run_started_at: datetime, max_tracks: Optional[int] = None,
    ) -> Iterator[Track]:
        """Yield unblocked downloaded tracks not yet checked in this run,
        stalest first, committing after each batch.

        Every yielded row gets ``last_checked_at >= run_started_at`` or leaves
        DOWNLOADED, so re-querying from the top after each commit never
        returns it again — no offset/keyset drift as rows are updated.
        """
        remaining = max_tracks if max_tracks is not None else None
        while remaining is None or remaining > 0:
            limit = COMMIT_BATCH_SIZE if remaining is None else min(COMMIT_BATCH_SIZE, remaining)
            batch = (
                session.query(Track)
                .filter(
                    Track.status == TrackStatus.DOWNLOADED.value,
                    Track.file_path.isnot(None),
                    Track.blocked.is_(False),
                    or_(
                        Track.last_checked_at.is_(None),
                        Track.last_checked_at < run_started_at,
                    ),
                )
                .order_by(Track.last_checked_at.asc().nulls_first(), Track.id.asc())
                .limit(limit)
                .all()
            )
            if not batch:
                return
            for track in batch:
                yield track
            if remaining is not None:
                remaining -= len(batch)
            session.commit()
