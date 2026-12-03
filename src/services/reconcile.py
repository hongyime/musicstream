"""services/reconcile.py — disk-library reconciliation (plan item E).

Links unowned audio files already on disk to tracks that have no file, and
removes quarantine copies (``<name>.<ext>.orphan-<ts>``) that are byte-exact
duplicates of the file beside them.

Memory: the DB side is streamed in keyset chunks (``Track.id > last_id``,
``chunk_size`` rows, only the needed columns) instead of loading every
unlinked Track; the disk side is one compact ``(artist, title) -> [path]``
index. Ownership of a candidate is checked per candidate through the
``tracks.file_path`` index, so no full owned-path set is held either.

Safety: ``dry_run=True`` (the default) touches neither files nor rows. An
adopted file must be readable audio of the expected length whose tags (if
any) match the track; only exact-SHA quarantine duplicates are deleted.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from src.ingestion.organiser import (
    _ADOPT_DURATION_TOLERANCE_S,
    _ADOPT_MIN_BYTES,
    _loose_match,
    _norm,
)
from src.models import Track, TrackStatus
from src.utils import compute_sha256

logger = logging.getLogger(__name__)

_AUDIO_EXTS = frozenset({".flac", ".mp3", ".m4a", ".ogg", ".opus"})
_FORMAT_PREFERENCE = {"flac": 0, "mp3": 1}
_ORPHAN_RE = re.compile(r"^(?P<base>.+\.(?:aac|flac|m4a|mp3|ogg|opus|wav|wma))\.orphan-\d+(?:-\w+)?$",
                        re.IGNORECASE)
_TRACK_NO_PREFIX = re.compile(r"^\d{1,3}\s*-\s*")

DiskIndex = dict[tuple[str, str], list[str]]


def _index_disk(media_root: Path) -> tuple[DiskIndex, list[Path]]:
    """Index audio files by (artist folder, title) and collect quarantine copies."""
    index: DiskIndex = {}
    orphans: list[Path] = []
    for root, _dirs, files in os.walk(media_root):
        for name in files:
            path = Path(root) / name
            if _ORPHAN_RE.match(name):
                orphans.append(path)
                continue
            if path.suffix.lower() not in _AUDIO_EXTS:
                continue
            parts = path.relative_to(media_root).parts
            if len(parts) < 2:
                continue
            title = _TRACK_NO_PREFIX.sub("", path.stem)
            index.setdefault((_norm(parts[0]), _norm(title)), []).append(str(path))
    for paths in index.values():
        paths.sort(key=lambda p: _FORMAT_PREFERENCE.get(Path(p).suffix.lstrip(".").lower(), 9))
    return index, orphans


def _verify_candidate(path: str, track: Track) -> bool:
    """Readable audio, plausible size, expected length, and tags (if present) agree."""
    try:
        if os.path.getsize(path) < _ADOPT_MIN_BYTES:
            return False
        import mutagen
        audio = mutagen.File(path, easy=True)
    except Exception:  # noqa: BLE001 — unreadable means "not adoptable"
        return False
    if audio is None or getattr(audio, "info", None) is None:
        return False
    if track.duration_ms:
        if abs(float(audio.info.length) - track.duration_ms / 1000.0) > _ADOPT_DURATION_TOLERANCE_S:
            return False
    tags = audio.tags or {}
    for key, expected in (("title", track.title), ("artist", track.artist)):
        values = tags.get(key) if hasattr(tags, "get") else None
        if values and not _loose_match(str(values[0]), expected):
            return False
    return True


def _owned(session: Session, path: str) -> bool:
    return session.execute(
        select(Track.id).where(Track.file_path == path).limit(1)
    ).first() is not None


def _unlinked_chunks(session: Session, chunk_size: int):
    last_id = 0
    while True:
        rows = list(session.scalars(
            select(Track)
            .options(load_only(Track.id, Track.title, Track.artist, Track.album_artist,
                               Track.duration_ms, Track.download_method, Track.status))
            .where(
                Track.id > last_id,
                Track.file_path.is_(None),
                Track.blocked.is_(False),
                # A worker may be about to file its own download for this row.
                Track.status != TrackStatus.DOWNLOADING.value,
            )
            .order_by(Track.id)
            .limit(chunk_size)
        ))
        if not rows:
            return
        last_id = rows[-1].id
        yield rows


def reconcile_disk(
    session: Session,
    media_root: str,
    *,
    dry_run: bool = True,
    chunk_size: int = 1000,
) -> dict[str, Any]:
    root = Path(media_root)
    if not root.is_dir():
        raise FileNotFoundError(f"Media root is unavailable: {root}")

    index, orphans = _index_disk(root)
    claimed: set[str] = set()
    would_link = linked = rejected = 0

    for chunk in _unlinked_chunks(session, chunk_size):
        for track in chunk:
            keys = {(_norm(a), _norm(track.title)) for a in (track.album_artist, track.artist) if a}
            for key in keys:
                for path in index.get(key, ()):
                    if path in claimed or _owned(session, path):
                        continue
                    if not _verify_candidate(path, track):
                        rejected += 1
                        continue
                    claimed.add(path)
                    would_link += 1
                    if not dry_run:
                        track.file_path = path
                        track.file_size_bytes = os.path.getsize(path)
                        track.file_sha256 = compute_sha256(path)
                        track.format = Path(path).suffix.lstrip(".").lower()
                        track.status = TrackStatus.DOWNLOADED.value
                        track.download_method = track.download_method or "disk_reconcile"
                        linked += 1
                    break
                else:
                    continue
                break
        if not dry_run:
            session.commit()
        # Drop this chunk's ORM objects so memory stays flat across 1M+ rows.
        for track in chunk:
            if track in session:
                session.expunge(track)

    duplicate_orphans = deleted_orphans = 0
    reclaimable_bytes = 0
    for orphan in orphans:
        match = _ORPHAN_RE.match(orphan.name)
        base = orphan.with_name(match.group("base")) if match else None
        try:
            if base is None or not base.is_file():
                continue
            if orphan.stat().st_size != base.stat().st_size:
                continue
            if compute_sha256(str(orphan)) != compute_sha256(str(base)):
                continue
            size = orphan.stat().st_size
        except OSError as exc:
            logger.warning("Skipping orphan %s: %s", orphan, exc)
            continue
        duplicate_orphans += 1
        reclaimable_bytes += size
        if not dry_run:
            try:
                orphan.unlink()
                deleted_orphans += 1
            except OSError as exc:
                logger.warning("Could not delete duplicate orphan %s: %s", orphan, exc)

    report = {
        "dry_run": dry_run,
        "would_link": would_link,
        "linked": linked,
        "rejected": rejected,
        "duplicate_orphans": duplicate_orphans,
        "deleted_orphans": deleted_orphans,
        "kept_orphans": len(orphans) - duplicate_orphans,
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_gb": round(reclaimable_bytes / 1024 ** 3, 3),
    }
    logger.info("reconcile_disk: %s", report)
    return report
