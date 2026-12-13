"""
musicstream/ingestion/organiser.py — File organisation

Moves a downloaded audio file from temp/ into an organised directory
structure on the external HDD, computes a SHA-256 checksum, and updates the
DB record.

Directory structure:
    {media_drive}/{Album Artist}/{Album} ({Year})/{NN} - {Title}.{ext}

Rules:
  - Year is omitted from the album folder name when track.year is empty/None.
  - Track-number prefix (NN, zero-padded to 2 digits) is omitted when
    track.track_number is None → filename becomes just "{Title}.{ext}".
  - Filename sanitisation: characters  < > : " / \\ | ? *  are replaced with
    underscore, result is capped at 200 chars, and leading/trailing periods
    and spaces are stripped.
  - If the computed final path already exists in the DB (another track owns it),
    a numeric suffix " (2)", " (3)", … is appended to the stem until the path
    is unique.
  - SHA-256 is computed from the FINAL file at its FINAL path (not temp path).
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.exceptions import OrganiserError
from src.models import DownloadIntent, Track, TrackStatus
from src.utils import compute_sha256

logger = logging.getLogger(__name__)

# Characters forbidden in file/directory names on Windows and most POSIX systems.
_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*]')

# Windows reserved device names that cannot be used as filenames, even with extensions.
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


# Unowned-file adoption thresholds (B2). A real track is far above 100 kB;
# truncated remnants from crashed runs (e.g. 597 kB stubs) fail on duration.
_ADOPT_MIN_BYTES = 100_000
_ADOPT_DURATION_TOLERANCE_S = 5.0

_NON_ALNUM_RE = re.compile(r"[^0-9a-z]+")
_HARDLINK_UNSUPPORTED = {
    errno.EPERM,
    errno.EOPNOTSUPP,
    errno.ENOTSUP,
    errno.EXDEV,
}


def _copy_to_unique_path(source: str, base_path: str) -> str:
    """Copy to an exclusively-created sibling, then remove the source."""
    suffix = 0
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    mode = stat.S_IMODE(os.stat(source, follow_symlinks=False).st_mode)

    while True:
        destination = base_path if suffix == 0 else f"{base_path}-{suffix}"
        try:
            destination_fd = os.open(destination, flags, mode)
        except FileExistsError:
            suffix += 1
            continue
        break

    try:
        with open(source, "rb") as source_file, os.fdopen(destination_fd, "wb") as destination_file:
            shutil.copyfileobj(source_file, destination_file)
            destination_file.flush()
            os.fsync(destination_file.fileno())
    except OSError:
        try:
            os.unlink(destination)
        except OSError as cleanup_error:
            logger.warning(
                "Could not remove incomplete quarantine copy %r: %s",
                destination, cleanup_error,
            )
        raise

    os.unlink(source)
    return destination


def _move_to_unique_quarantine(source: str, base_path: str) -> str:
    """Move without replacing a destination, including on POSIX filesystems."""
    suffix = 0
    while True:
        destination = base_path if suffix == 0 else f"{base_path}-{suffix}"
        try:
            # Creating a hard link is atomic and fails if the name is occupied.
            os.link(source, destination, follow_symlinks=False)
        except FileExistsError:
            suffix += 1
            continue
        except OSError as exc:
            if exc.errno in _HARDLINK_UNSUPPORTED:
                return _copy_to_unique_path(source, base_path)
            raise

        os.unlink(source)
        return destination


def _norm(value: Optional[str]) -> str:
    return _NON_ALNUM_RE.sub(" ", (value or "").casefold()).strip()


def _loose_match(tag_value: Optional[str], db_value: Optional[str]) -> bool:
    """Case/punctuation-insensitive match; containment allows multi-artist
    tags ("A, B") and suffixed titles ("Song - Remastered")."""
    a, b = _norm(tag_value), _norm(db_value)
    return bool(a and b) and (a == b or a in b or b in a)


class FileOrganiser:
    """Moves tagged audio files into an organised directory structure."""

    def __init__(
        self,
        media_drive: str,
    ) -> None:
        """
        Parameters
        ----------
        media_drive:
            Root path of the external HDD / media drive, e.g. ``/media`` or
            ``E:\\Music``.
        """
        self._media_drive = media_drive.rstrip("/\\")

    # ── Public API ─────────────────────────────────────────────────────────────

    def organise(
        self,
        temp_path: str,
        track: Track,
        session: Session,
        *,
        replace_owned: bool = False,
        preserve_claim: bool = False,
        claim_owner: Optional[str] = None,
    ) -> str:
        """
        Move *temp_path* into the organised directory structure.

        ``replace_owned`` is set by callers re-downloading a track that already
        has a file (``upgrade_pass``): a different file at the track's own
        destination is then atomically replaced instead of being kept, and an
        unowned file at the destination is never adopted in place of the fresh
        download. With the default ``False`` an owned destination is reused
        only when its checksum matches, and a valid unowned file (matching
        tags, duration and size) is adopted instead of quarantined.

        Steps:
          1. Determine the target extension from *temp_path*.
          2. Build the canonical final path via ``_build_path()``.
          3. Resolve any file-path collision in the DB.
          4. Create parent directories.
          5. Move the file with ``shutil.move()``.
          6. Compute SHA-256 of the final file.
          7. Update the DB record.

        Returns
        -------
        str
            The absolute path where the file now lives.

        Raises
        ------
        OrganiserError
            If the move fails or the DB update cannot be completed.
        """
        if preserve_claim and not claim_owner:
            raise OrganiserError("Cannot organize a claimed download without its owner token")

        ext = Path(temp_path).suffix.lower()  # e.g. ".flac" or ".mp3"
        fmt = ext.lstrip(".")                  # "flac" or "mp3"

        final_path = self._build_path(track, ext)
        final_path = self._resolve_collision(final_path, track.id, session)
        if os.path.exists(final_path) and track.file_path == final_path:
            existing_sha = self._compute_sha256(final_path)
            if replace_owned:
                temp_sha = self._compute_sha256(temp_path)
                if temp_sha != existing_sha:
                    return self._replace_owned_file(
                        temp_path, final_path, track, session, temp_sha, fmt,
                        preserve_claim=preserve_claim,
                        claim_owner=claim_owner,
                    )
            elif not track.file_sha256 or existing_sha != track.file_sha256:
                raise OrganiserError(
                    f"Track {track.id} owns {final_path!r}, but its checksum does not match"
                )
            return self._finalize_in_place(
                session, track, final_path, existing_sha, fmt,
                preserve_claim=preserve_claim,
                claim_owner=claim_owner,
            )

        if (
            not replace_owned
            and os.path.exists(final_path)
            and self._verify_unowned_candidate(final_path, temp_path, track)
        ):
            logger.info(
                "Adopting verified unowned file at %r for track %d (tags, duration "
                "and size match); fresh download left for temp cleanup",
                final_path, track.id,
            )
            return self._finalize_in_place(
                session, track, final_path, self._compute_sha256(final_path), fmt,
                preserve_claim=preserve_claim,
                claim_owner=claim_owner,
            )

        sha256 = self._compute_sha256(temp_path)
        if preserve_claim:
            self._lock_download_claim(session, track, claim_owner)
        session.merge(DownloadIntent(track_id=track.id, staged_path=temp_path,
                                     target_path=final_path, expected_sha256=sha256, format=fmt))
        session.commit()
        if preserve_claim:
            self._lock_download_claim(session, track, claim_owner)

        # Create parent directories
        try:
            os.makedirs(os.path.dirname(final_path), exist_ok=True)
        except OSError as exc:
            raise OrganiserError(
                f"Cannot create directory for {final_path!r}: {exc}"
            ) from exc

        # ── Filesystem orphan check ───────────────────────────────────────────
        # _resolve_collision only checks the DB. A file may already exist at
        # final_path with no DB row pointing at it (a previous crashed run, a
        # manual `mv`, etc.). On the same filesystem shutil.move becomes
        # os.rename which silently overwrites — destroying the user's file.
        # Quarantine any orphan to <name>.orphan-<unix_ts> instead.
        if os.path.exists(final_path):
            quarantine_base = f"{final_path}.orphan-{int(time.time())}"
            try:
                quarantine_path = _move_to_unique_quarantine(final_path, quarantine_base)
            except OSError as exc:
                raise OrganiserError(
                    f"Refusing to overwrite orphan at {final_path!r}; "
                    f"could not quarantine: {exc}"
                ) from exc
            logger.warning(
                "Orphan file at destination %r (no DB row owns it); "
                "quarantined to %r before move",
                final_path, quarantine_path,
            )

        # ── Atomic move + DB commit ────────────────────────────────────────────
        # Original code: shutil.move(); compute sha256; _update_db(); commit
        # implicitly by caller. A SIGKILL between move and commit leaves the
        # file at final_path with the DB row still pointing at the temp path
        # (or with stale state) — orphan + duplicate-download on retry.
        #
        # The durable intent allows startup recovery if the process exits between
        # moving the file and committing its database path. Tags remain best-effort.
        #
        # Cross-filesystem move pitfall: `shutil.move()` falls back to
        # copy2() + unlink() when src/dst are on different mounts.  Both
        # copy2 (timestamps + mode + xattrs) AND copy (mode only) call
        # os.chmod, which raises EPERM on bind-mounted exFAT/SMB volumes
        # even when the data write succeeds.  Verified at runtime:
        # only shutil.copyfile (data-only, no metadata) survives.  We
        # don't need mtime/mode preservation for media files anyway —
        # tagger sets them as part of metadata write.
        try:
            shutil.move(temp_path, final_path, copy_function=shutil.copyfile)
            logger.info("Moved %r → %r", temp_path, final_path)
        except (OSError, shutil.Error) as exc:
            raise OrganiserError(
                f"Failed to move {temp_path!r} to {final_path!r}: {exc}"
            ) from exc

        try:
            if self._compute_sha256(final_path) != sha256:
                raise OrganiserError(f"Checksum changed while moving {temp_path!r}")
            size = os.path.getsize(final_path)
            self._update_db(
                session, track, final_path, sha256, size, fmt,
                preserve_claim=preserve_claim,
                claim_owner=claim_owner,
            )
            session.delete(session.get(DownloadIntent, track.id))
            # Force the SQL UPDATE to flush so we know the DB will accept it
            # while the file is still recoverable.
            session.flush()
            session.commit()
        except Exception:
            # Roll the file back to temp so the caller's retry path can pick
            # up where it left off. Best-effort — if even the rollback fails,
            # log loudly and re-raise; the file is now "stuck" but at least
            # the operator gets a clear signal.
            logger.error(
                "Post-move step failed for track %d; rolling file back from "
                "%r to %r so next run can retry cleanly",
                track.id, final_path, temp_path,
            )
            try:
                if os.path.exists(final_path):
                    os.makedirs(os.path.dirname(temp_path), exist_ok=True)
                    # Same EPERM-on-metadata defence as the forward move:
                    # copy_function=shutil.copyfile (data-only).
                    shutil.move(final_path, temp_path, copy_function=shutil.copyfile)
                session.rollback()
            except Exception as rollback_exc:  # noqa: BLE001
                logger.critical(
                    "Rollback move failed for track %d: file at %r, "
                    "temp %r, rollback err=%s — manual intervention required",
                    track.id, final_path, temp_path, rollback_exc,
                )
            raise

        # Sidecar artwork (cover.jpg in album dir, folder.jpg in artist dir).
        # Most media players and file browsers expect these as separate JPEGs
        # even when the audio file already has embedded artwork. Non-fatal.
        try:
            self._write_sidecar_artwork(final_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Sidecar artwork write failed (non-fatal): %s", exc)

        return final_path

    # ── Same-path finalize / replace / adopt helpers ──────────────────────────

    def _finalize_in_place(
        self,
        session: Session,
        track: Track,
        final_path: str,
        sha256: str,
        fmt: str,
        *,
        preserve_claim: bool = False,
        claim_owner: Optional[str] = None,
    ) -> str:
        """Point *track* at a file already sitting at *final_path*."""
        if preserve_claim:
            self._lock_download_claim(session, track, claim_owner)
        self._update_db(session, track, final_path, sha256,
                        os.path.getsize(final_path), fmt,
                        preserve_claim=preserve_claim, claim_owner=claim_owner)
        intent = session.get(DownloadIntent, track.id)
        if intent:
            session.delete(intent)
        session.commit()
        try:
            self._write_sidecar_artwork(final_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Sidecar artwork write failed (non-fatal): %s", exc)
        return final_path

    def _replace_owned_file(
        self,
        temp_path: str,
        final_path: str,
        track: Track,
        session: Session,
        temp_sha: str,
        fmt: str,
        *,
        preserve_claim: bool = False,
        claim_owner: Optional[str] = None,
    ) -> str:
        """Atomically overwrite the track's own file with *temp_path*.

        The new bytes are staged next to the destination (same filesystem) and
        swapped in with ``os.replace``, so readers see either the old or the new
        file, never a partial one. The durable intent is committed first: if the
        process dies after the swap, startup reconciliation finalizes the row.
        """
        import uuid

        if preserve_claim:
            self._lock_download_claim(session, track, claim_owner)
        session.merge(DownloadIntent(track_id=track.id, staged_path=temp_path,
                                     target_path=final_path, expected_sha256=temp_sha,
                                     format=fmt))
        session.commit()
        if preserve_claim:
            self._lock_download_claim(session, track, claim_owner)

        staging = f"{final_path}.partial-{uuid.uuid4().hex[:8]}"
        try:
            shutil.copyfile(temp_path, staging)
            if self._compute_sha256(staging) != temp_sha:
                raise OrganiserError(f"Checksum changed while staging {temp_path!r}")
            os.replace(staging, final_path)
        except (OSError, shutil.Error, OrganiserError) as exc:
            try:
                os.unlink(staging)
            except OSError:
                pass
            session.delete(session.get(DownloadIntent, track.id))
            session.commit()
            if isinstance(exc, OrganiserError):
                raise
            raise OrganiserError(
                f"Failed to replace {final_path!r} with {temp_path!r}: {exc}"
            ) from exc
        logger.info("Replaced owned file %r with upgraded download %r", final_path, temp_path)

        try:
            os.unlink(temp_path)
        except OSError as exc:
            logger.debug("Could not remove consumed temp %r: %s", temp_path, exc)

        # On a failure past this point the intent stays committed, so startup
        # reconciliation finalizes the (already swapped-in) file.
        self._update_db(session, track, final_path, temp_sha,
                        os.path.getsize(final_path), fmt,
                        preserve_claim=preserve_claim, claim_owner=claim_owner)
        session.delete(session.get(DownloadIntent, track.id))
        session.commit()
        try:
            self._write_sidecar_artwork(final_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Sidecar artwork write failed (non-fatal): %s", exc)
        return final_path

    def _verify_unowned_candidate(self, existing: str, temp_path: str, track: Track) -> bool:
        """True when an unowned file at the destination is a complete copy of
        this track that is at least as good as the fresh download.

        Requires: >= ``_ADOPT_MIN_BYTES``; readable audio whose duration is
        within ``_ADOPT_DURATION_TOLERANCE_S`` of the track (or of the fresh
        download when the track has no duration); embedded title and artist
        matching the track; and bitrate not meaningfully below the download.
        Anything unreadable or ambiguous returns False (→ quarantine).
        """
        try:
            if os.path.getsize(existing) < _ADOPT_MIN_BYTES:
                return False
            import mutagen

            audio = mutagen.File(existing, easy=True)
            if audio is None or getattr(audio, "info", None) is None:
                return False
            fresh = mutagen.File(temp_path, easy=True)
            fresh_info: Any = getattr(fresh, "info", None)
            fresh_length = float(getattr(fresh_info, "length", 0.0) or 0.0)

            if track.duration_ms:
                expected = track.duration_ms / 1000.0
            elif fresh_length > 0:
                expected = fresh_length
            else:
                return False
            if abs(float(audio.info.length) - expected) > _ADOPT_DURATION_TOLERANCE_S:
                return False

            tags = audio.tags or {}
            tag_title = " ".join(tags.get("title") or [])
            tag_artist = " ".join(tags.get("artist") or [])
            if not (_loose_match(tag_title, track.title)
                    and _loose_match(tag_artist, track.artist)):
                return False

            existing_rate = getattr(audio.info, "bitrate", 0) or 0
            fresh_rate = (getattr(fresh_info, "bitrate", 0) or 0) if fresh_info else 0
            if existing_rate and fresh_rate and existing_rate < 0.9 * fresh_rate:
                return False
            return True
        except Exception as exc:  # noqa: BLE001 — unreadable means "do not adopt"
            logger.debug("Unowned candidate %r failed verification: %s", existing, exc)
            return False

    # ── Path building ──────────────────────────────────────────────────────────

    def _build_path(self, track: Track, ext: Optional[str] = None) -> str:
        """
        Build the canonical destination path for *track*.

        Format::

            {media_drive}/{Album Artist}/{Album} ({Year})/{NN} - {Title}.{ext}

        - Year is omitted when ``track.year`` is falsy.
        - ``NN`` prefix is omitted when ``track.track_number`` is ``None``.
        - Every path component is sanitised via ``_sanitize()``.

        Parameters
        ----------
        track:
            The ORM Track object.
        ext:
            File extension including the leading dot, e.g. ``".flac"``.
            When ``None`` the extension is derived from ``track.format``
            (``"flac"`` → ``".flac"``, ``"mp3"`` → ``".mp3"``).

        Returns
        -------
        str
            Absolute path string (not yet guaranteed to be unique in the DB).
        """
        if ext is None:
            fmt = track.format or "mp3"
            ext = f".{fmt}"

        # ── Album Artist folder ────────────────────────────────────────────────
        album_artist = track.album_artist or track.artist or "Unknown Artist"
        artist_folder = self._sanitize(album_artist)

        # ── Album folder ───────────────────────────────────────────────────────
        album = track.album or "Unknown Album"
        if track.year:
            album_folder = self._sanitize(f"{album} ({track.year})")
        else:
            album_folder = self._sanitize(album)

        # ── Filename ───────────────────────────────────────────────────────────
        title = track.title or "Unknown Title"
        if track.track_number is not None:
            nn = str(track.track_number).zfill(2)
            filename = self._sanitize(f"{nn} - {title}") + ext
        else:
            filename = self._sanitize(title) + ext

        return os.path.join(self._media_drive, artist_folder, album_folder, filename)

    # ── Sanitisation ───────────────────────────────────────────────────────────

    def _sanitize(self, name: str) -> str:
        """
        Sanitise a file or directory name component.

        - Replaces ``< > : " / \\ | ? *`` with ``_``.
        - Truncates to 200 characters.
        - Strips leading and trailing periods and spaces.
        - Prefixes/suffixes Windows reserved device names to avoid filesystem errors.

        Parameters
        ----------
        name:
            Raw string to sanitise.

        Returns
        -------
        str
            Sanitised string safe for use as a path component.
        """
        sanitised = _FORBIDDEN_RE.sub("_", name)
        sanitised = sanitised[:200]
        sanitised = sanitised.strip(". ")
        
        # Check for Windows reserved names (case-insensitive check on stem only)
        # Split at first dot to get the stem before extension
        stem = sanitised.split(".", 1)[0]
        if stem.upper() in _WINDOWS_RESERVED:
            # Prefix with underscore to avoid reserved name (e.g., "_CON_")
            sanitised = f"_{stem}_" + sanitised[len(stem):]
        
        return sanitised

    # ── SHA-256 ────────────────────────────────────────────────────────────────

    def _compute_sha256(self, path: str) -> str:
        """Delegate to shared utility; wrap OSError as OrganiserError."""
        try:
            return compute_sha256(path)
        except OSError as exc:
            raise OrganiserError(f"Cannot read file for SHA-256: {path!r}: {exc}") from exc

    # ── Sidecar artwork ────────────────────────────────────────────────────────

    def _write_sidecar_artwork(self, audio_path: str) -> None:
        """Extract embedded artwork from *audio_path* and write sidecar
        files: ``cover.jpg`` in the album directory and ``folder.jpg`` in the
        artist directory. Existing files are not overwritten so a higher-quality
        replacement put there manually is preserved across re-runs.
        """
        from src.ingestion.artwork_checker import extract_first_artwork

        try:
            art_bytes = extract_first_artwork(audio_path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("extract_first_artwork failed for %r: %s", audio_path, exc)
            return

        if not art_bytes:
            logger.debug("No embedded artwork found in %r; skipping sidecars", audio_path)
            return

        album_dir = os.path.dirname(audio_path)
        artist_dir = os.path.dirname(album_dir)

        targets = [
            (os.path.join(album_dir, "cover.jpg"), "album cover"),
            (os.path.join(artist_dir, "folder.jpg"), "artist folder"),
        ]

        for target_path, label in targets:
            if not target_path or os.path.dirname(target_path) in ("", os.sep, "/", "\\"):
                continue
            if os.path.exists(target_path):
                logger.debug("Sidecar %s already exists at %r; preserving.", label, target_path)
                continue
            try:
                with open(target_path, "wb") as fh:
                    fh.write(art_bytes)
                logger.info("Wrote %s sidecar: %s (%d bytes)", label, target_path, len(art_bytes))
            except OSError as exc:
                logger.warning("Could not write %s sidecar to %r: %s", label, target_path, exc)

    # ── DB update ──────────────────────────────────────────────────────────────

    def _lock_download_claim(
        self,
        session: Session,
        track: Track,
        claim_owner: Optional[str],
    ) -> None:
        if not claim_owner:
            raise OrganiserError("Cannot organize a claimed download without its owner token")
        with session.no_autoflush:
            owner = session.execute(
                select(Track.claim_owner)
                .where(
                    Track.id == track.id,
                    Track.status == TrackStatus.DOWNLOADING.value,
                    Track.claim_owner == claim_owner,
                )
                .with_for_update()
            ).scalar_one_or_none()
        if owner is None:
            raise OrganiserError(
                f"Download claim for track {track.id} is no longer owned by this worker"
            )

    def _update_db(
        self,
        session: Session,
        track: Track,
        final_path: str,
        sha256: str,
        size: int,
        fmt: str,
        *,
        preserve_claim: bool = False,
        claim_owner: Optional[str] = None,
    ) -> None:
        """
        Persist file metadata and pipeline state to the database.

        Sets:
          - ``file_path``       → *final_path*
          - ``file_sha256``     → *sha256*
          - ``file_size_bytes`` → *size*
          - ``status``          → ``'downloaded'``
          - ``format``          → ``'flac'`` or ``'mp3'``

        Parameters
        ----------
        session:
            Active SQLAlchemy session (caller is responsible for commit).
        track:
            The ORM Track object to update.
        final_path:
            Absolute path where the file now lives.
        sha256:
            Hex-encoded SHA-256 digest of the final file.
        size:
            File size in bytes.
        fmt:
            Audio format string: ``'flac'`` or ``'mp3'``.
        """
        if preserve_claim:
            self._lock_download_claim(session, track, claim_owner)
        track.file_path = final_path
        track.file_sha256 = sha256
        track.file_size_bytes = size
        track.format = fmt
        if not preserve_claim:
            track.status = TrackStatus.DOWNLOADED.value
            track.claimed_at = None
            track.heartbeat_at = None
            track.claim_owner = None
            track.daemon_run_id = None
        session.add(track)
        logger.debug(
            "DB updated for track %d: path=%r sha256=%s… size=%d fmt=%s",
            track.id,
            final_path,
            sha256[:12],
            size,
            fmt,
        )

    # ── Collision resolution ───────────────────────────────────────────────────

    def _resolve_collision(
        self, proposed_path: str, track_id: Optional[int], session: Session
    ) -> str:
        """
        Ensure *proposed_path* is not already owned by a different track in the DB.

        If a collision is detected the stem is suffixed with `` (2)``, `` (3)``,
        … until a free path is found.

        Parameters
        ----------
        proposed_path:
            The initially computed destination path.
        track_id:
            The ``id`` of the track being organised (may be ``None`` for new
            tracks not yet persisted).  A path owned by *this* track is not
            considered a collision.
        session:
            Active SQLAlchemy session used for the uniqueness query.

        Returns
        -------
        str
            A path that is not currently assigned to any other track in the DB.
        """
        path = proposed_path
        stem_path = Path(proposed_path)
        stem = stem_path.stem
        ext = stem_path.suffix
        parent = str(stem_path.parent)

        counter = 2
        while True:
            existing = (
                session.query(Track)
                .filter(Track.file_path == path)
                .first()
            )
            if existing is None or existing.id == track_id:
                # Path is free (or already owned by this track)
                return path
            # Collision with a different track — try next suffix
            new_stem = f"{stem} ({counter})"
            path = os.path.join(parent, new_stem + ext)
            counter += 1
