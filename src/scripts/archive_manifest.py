"""Bounded, resumable, report-only archive manifest (SPEC.md §W4 T41).

Walks known Track rows in stable id order, hashes each file once with the
existing streaming SHA-256 helper, and writes versioned JSONL containing only
media-root-relative paths. Entries are written to a ``.partial`` sibling with
a checkpoint beside the output; the previous complete manifest is atomically
replaced only when a run finishes. Nothing here writes media files or updates
database records.

Exit codes: 0 = manifest completed, 3 = stopped partial by a caller bound
(resume with ``--resume`` to continue from the checkpoint).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from src.core.config import MEDIA_DIR
from src.models import Track
from src.utils import compute_sha256

MANIFEST_VERSION = 1
MANIFEST_KIND = "musicstream-archive-manifest"
EXIT_COMPLETE = 0
EXIT_PARTIAL = 3


def _resolve(raw_path: str, media_root: Path) -> tuple[Path, str]:
    path = Path(raw_path)
    absolute = path if path.is_absolute() else media_root / path
    root = media_root.resolve()
    try:
        relative = absolute.resolve().relative_to(root).as_posix()
    except ValueError:
        relative = path.name
    return absolute, relative


def entry_for_track(track: Track, media_root: Path) -> dict[str, Any]:
    absolute, relative = _resolve(track.file_path or "", media_root)
    fmt = (track.format or absolute.suffix.lstrip(".") or "").lower() or None
    entry: dict[str, Any] = {
        "v": MANIFEST_VERSION,
        "track_id": track.id,
        "path": relative,
        "format": fmt,
        "sha256": None,
        "size_bytes": None,
        "status": "missing",
    }
    try:
        stat = os.stat(absolute)
    except FileNotFoundError:
        return entry
    except OSError:
        entry["status"] = "error"
        return entry
    if not os.path.isfile(absolute):
        return entry
    entry["size_bytes"] = stat.st_size
    try:
        entry["sha256"] = compute_sha256(str(absolute))
    except OSError:
        entry["status"] = "error"
        return entry
    entry["status"] = "ok"
    return entry


def _write_checkpoint(checkpoint_path: Path, last_track_id: Optional[int], entries: int) -> None:
    tmp_path = checkpoint_path.with_name(checkpoint_path.name + ".tmp")
    payload = {"version": MANIFEST_VERSION, "last_track_id": last_track_id, "entries": entries}
    tmp_path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, checkpoint_path)


def _read_checkpoint(checkpoint_path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def run_manifest(
    session: Session,
    output: Path,
    media_root: Path,
    *,
    max_tracks: Optional[int] = None,
    max_seconds: Optional[float] = None,
    resume: bool = False,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    output = Path(output)
    media_root = Path(media_root)
    output.parent.mkdir(parents=True, exist_ok=True)
    partial_path = output.with_name(output.name + ".partial")
    checkpoint_path = output.with_name(output.name + ".checkpoint.json")

    last_track_id: Optional[int] = None
    entries = 0
    resuming = bool(resume and partial_path.exists() and checkpoint_path.exists())
    if resuming:
        checkpoint = _read_checkpoint(checkpoint_path) or {}
        last_track_id = checkpoint.get("last_track_id")
        entries = int(checkpoint.get("entries") or 0)
    else:
        partial_path.write_text(
            json.dumps(
                {"version": MANIFEST_VERSION, "kind": MANIFEST_KIND},
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    deadline = monotonic() + max_seconds if max_seconds is not None else None
    processed = 0
    stopped_early = False

    query = (
        session.query(Track)
        .filter(Track.file_path.isnot(None), Track.file_path != "")
        .order_by(Track.id.asc())
    )
    if resuming and last_track_id is not None:
        query = query.filter(Track.id > int(last_track_id))

    with partial_path.open("a", encoding="utf-8") as fh:
        for track in query.yield_per(500):
            if max_tracks is not None and processed >= max_tracks:
                stopped_early = True
                break
            if deadline is not None and monotonic() >= deadline:
                stopped_early = True
                break
            fh.write(json.dumps(entry_for_track(track, media_root), sort_keys=True) + "\n")
            fh.flush()
            processed += 1
            entries += 1
            last_track_id = track.id
            _write_checkpoint(checkpoint_path, last_track_id, entries)
        fh.flush()
        os.fsync(fh.fileno())

    if stopped_early:
        return {
            "status": "partial",
            "processed": processed,
            "entries": entries,
            "last_track_id": last_track_id,
            "manifest_path": str(partial_path),
        }

    os.replace(partial_path, output)
    checkpoint_path.unlink(missing_ok=True)
    return {
        "status": "completed",
        "processed": processed,
        "entries": entries,
        "last_track_id": last_track_id,
        "manifest_path": str(output),
    }


def _read_entries(path: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if isinstance(record, dict) and record.get("kind") != MANIFEST_KIND:
            entries.append(record)
    return entries


def diff_manifests(previous: Path, current: Path) -> dict[str, Any]:
    old_entries = _read_entries(previous)
    new_entries = _read_entries(current)
    old_by_path = {e["path"]: e for e in old_entries}
    new_by_path = {e["path"]: e for e in new_entries}

    old_by_sha = {e["sha256"]: e["path"] for e in old_entries if e.get("sha256")}
    moved: list[dict[str, Any]] = []
    moved_from: set[str] = set()
    moved_to: set[str] = set()
    for entry in new_entries:
        sha = entry.get("sha256")
        if entry.get("status") == "ok" and sha and sha in old_by_sha:
            old_path = old_by_sha[sha]
            if old_path != entry["path"]:
                moved.append({"from": old_path, "to": entry["path"], "sha256": sha})
                moved_from.add(old_path)
                moved_to.add(entry["path"])

    added: list[str] = []
    changed: list[str] = []
    removed_or_missing: list[str] = []
    for path, entry in new_by_path.items():
        if path in moved_to:
            continue
        old = old_by_path.get(path)
        if old is None:
            added.append(path)
        elif entry.get("status") != "ok":
            removed_or_missing.append(path)
        elif entry.get("sha256") != old.get("sha256"):
            changed.append(path)
    for path in old_by_path:
        if path not in new_by_path and path not in moved_from:
            removed_or_missing.append(path)

    return {
        "added": sorted(added),
        "removed_or_missing": sorted(removed_or_missing),
        "moved": sorted(moved, key=lambda m: (m["from"], m["to"])),
        "changed": sorted(changed),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="Manifest JSONL path")
    parser.add_argument("--max-tracks", type=int, default=None, help="Stop after N tracks this run")
    parser.add_argument("--max-seconds", type=float, default=None, help="Stop after S seconds this run")
    parser.add_argument("--resume", action="store_true", help="Continue from the checkpoint partial")
    parser.add_argument("--diff", type=Path, default=None, help="Previous complete manifest to diff against")
    return parser


def main(
    argv: Optional[list[str]] = None,
    *,
    session_factory: Optional[Callable[[], Any]] = None,
    media_root: Optional[Path] = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    args = build_parser().parse_args(argv)
    if session_factory is None:
        from src.db import get_session, init_db

        init_db()
        session_factory = get_session
    root = Path(media_root) if media_root is not None else MEDIA_DIR

    with session_factory() as session:
        result = run_manifest(
            session,
            args.output,
            root,
            max_tracks=args.max_tracks,
            max_seconds=args.max_seconds,
            resume=args.resume,
            monotonic=monotonic,
        )

    if args.diff is not None:
        print(json.dumps(diff_manifests(args.diff, Path(result["manifest_path"])), indent=2, sort_keys=True))
    else:
        print(json.dumps(result, sort_keys=True))
    return EXIT_COMPLETE if result["status"] == "completed" else EXIT_PARTIAL


if __name__ == "__main__":
    sys.exit(main())
