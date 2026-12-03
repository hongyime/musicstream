"""services/reconcile.py — disk-library reconciliation (plan item E).

Links unowned audio files already on disk to tracks that have no file, and
removes quarantine copies (``<name>.<ext>.orphan-<ts>``) that are byte-exact
duplicates of the file beside them.

Memory: the DB side is streamed in keyset chunks (``Track.id > last_id``,
``chunk_size`` rows, only the needed columns) instead of loading every
unlinked Track; the disk side is one compact ``(artist, title) -> [path]``
index. Ownership is loaded once by streaming ``tracks.file_path`` and keeping
only paths that are in the disk index (so it is bounded by the index), instead
of one ``file_path = ?`` query per candidate: with ~1M pending rows sharing
artist/title with owned files, the per-candidate query made a dry run take
hours (2026-12-03 soak). Each chunk ends its read transaction, so a long run
never sits "idle in transaction".

Safety: ``dry_run=True`` (the default) touches neither files nor rows. An
adopted file must be readable audio of the expected length whose tags (if
any) match the track; only exact-SHA quarantine duplicates are deleted.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, NamedTuple, Optional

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


class _Probe(NamedTuple):
    """What verification needs from a file; ``None`` probe = not adoptable."""
    length_s: float
    title: Optional[str]
    artist: Optional[str]


ProbeCache = dict[str, Optional[_Probe]]


def _probe(path: str) -> Optional[_Probe]:
    try:
        if os.path.getsize(path) < _ADOPT_MIN_BYTES:
            return None
        import mutagen
        audio = mutagen.File(path, easy=True)
    except Exception:  # noqa: BLE001 — unreadable means "not adoptable"
        return None
    if audio is None or getattr(audio, "info", None) is None:
        return None
    tags = audio.tags or {}

    def first(key: str) -> Optional[str]:
        values = tags.get(key) if hasattr(tags, "get") else None
        return str(values[0]) if values else None

    return _Probe(float(audio.info.length), first("title"), first("artist"))


def _verify_candidate(path: str, track: Track, cache: Optional[ProbeCache] = None) -> bool:
    """Readable audio, plausible size, expected length, and tags (if present) agree.

    Each file is probed once per run: hundreds of pending tracks can share a
    title with the same compilation files, and mutagen may read a whole MP3
    to measure its length (2026-12-04: 132 GB read in 7.5 h without this)."""
    if cache is None:
        probe = _probe(path)
    elif path in cache:
        probe = cache[path]
    else:
        probe = cache[path] = _probe(path)
    if probe is None:
        return False
    if track.duration_ms:
        if abs(probe.length_s - track.duration_ms / 1000.0) > _ADOPT_DURATION_TOLERANCE_S:
            return False
    for value, expected in ((probe.title, track.title), (probe.artist, track.artist)):
        if value and not _loose_match(value, expected):
            return False
    return True


def _owned_paths(session: Session, index: DiskIndex) -> set[str]:
    """Paths in ``index`` that some track already owns (one streamed query)."""
    on_disk = {p for paths in index.values() for p in paths}
    owned: set[str] = set()
    rows = session.execute(
        select(Track.file_path).where(Track.file_path.isnot(None)).execution_options(yield_per=5000)
    )
    for (path,) in rows:
        if path in on_disk:
            owned.add(path)
    session.commit()  # end the read transaction
    return owned


def _owned_now(session: Session, path: str) -> bool:
    """Live ownership re-check, only for a verified candidate about to be linked."""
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
    logger.info("reconcile_disk: indexed %d title keys, %d quarantine copies",
                len(index), len(orphans))
    claimed = _owned_paths(session, index)
    would_link = linked = rejected = 0
    scanned = 0
    probes: ProbeCache = {}  # bounded by the unowned paths in the disk index

    for chunk in _unlinked_chunks(session, chunk_size):
        for track in chunk:
            keys = {(_norm(a), _norm(track.title)) for a in (track.album_artist, track.artist) if a}
            for key in keys:
                for path in index.get(key, ()):
                    if path in claimed:
                        continue
                    if not _verify_candidate(path, track, probes):
                        rejected += 1
                        continue
                    if not dry_run and _owned_now(session, path):
                        # A worker filed this path after the preload.
                        claimed.add(path)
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
        # Commit (apply) or just end the read transaction (dry run: nothing is
        # dirty), so a long run never holds a transaction open between chunks.
        session.commit()
        # Drop this chunk's ORM objects so memory stays flat across 1M+ rows.
        for track in chunk:
            if track in session:
                session.expunge(track)
        scanned += len(chunk)
        if scanned % (chunk_size * 100) < len(chunk):
            logger.info("reconcile_disk: scanned %d unlinked tracks, %d would link", scanned, would_link)
    session.commit()  # the final empty keyset SELECT opened one more read transaction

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
