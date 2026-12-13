from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.models import Base, Track
from src.scripts.archive_manifest import diff_manifests, main, run_manifest
from src.utils import compute_sha256


@pytest.fixture
def factory(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'archive.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def media(tmp_path: Path) -> Path:
    root = tmp_path / "media"
    root.mkdir()
    return root


def _add_track(factory, media: Path, relpath: str, content: bytes | None, fmt: str | None = None) -> int:
    if content is not None:
        target = media / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    with factory.begin() as session:
        track = Track(
            spotify_uri=f"spotify:track:{relpath}",
            title=relpath,
            artist="Artist",
            file_path=str(media / relpath),
            format=fmt,
        )
        session.add(track)
        session.flush()
        return track.id


def _entries(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and '"kind"' not in line
    ]


def _run(factory, output: Path, media: Path, **kwargs):
    with factory.begin() as session:
        return run_manifest(session, output, media, **kwargs)


def test_sorted_versioned_relative_entries(factory, media, tmp_path):
    first = _add_track(factory, media, "b.flac", b"one", fmt="flac")
    second = _add_track(factory, media, "a.mp3", b"two-two")
    third = _add_track(factory, media, "sub/c.flac", b"three")

    output = tmp_path / "manifest.jsonl"
    result = _run(factory, output, media)
    assert result["status"] == "completed"

    lines = output.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    assert header == {"version": 1, "kind": "musicstream-archive-manifest"}

    entries = _entries(output)
    assert [e["track_id"] for e in entries] == [first, second, third]
    assert [e["path"] for e in entries] == ["b.flac", "a.mp3", "sub/c.flac"]
    assert str(media) not in output.read_text(encoding="utf-8")
    assert entries[0]["sha256"] == compute_sha256(str(media / "b.flac"))
    assert entries[0]["format"] == "flac"
    assert entries[1]["format"] == "mp3"
    assert entries[1]["size_bytes"] == 7
    assert all(e["status"] == "ok" and e["v"] == 1 for e in entries)
    assert not (tmp_path / "manifest.jsonl.partial").exists()
    assert not (tmp_path / "manifest.jsonl.checkpoint.json").exists()


def test_missing_and_unreadable_entries(factory, media, tmp_path):
    _add_track(factory, media, "gone.flac", None)
    locked_id = _add_track(factory, media, "locked.flac", b"secret")
    locked = media / "locked.flac"
    locked.chmod(0o000)
    try:
        output = tmp_path / "manifest.jsonl"
        result = _run(factory, output, media)
        assert result["status"] == "completed"
        entries = {e["path"]: e for e in _entries(output)}
        assert entries["gone.flac"]["status"] == "missing"
        assert entries["gone.flac"]["sha256"] is None
        locked_entry = entries["locked.flac"]
        if os.geteuid() == 0:
            assert locked_entry["status"] == "ok"
        else:
            assert locked_entry["status"] == "error"
            assert locked_entry["sha256"] is None
        assert locked_entry["track_id"] == locked_id
    finally:
        locked.chmod(0o644)


def test_bounded_resume_preserves_previous_complete(factory, media, tmp_path):
    for name in ("one.flac", "two.flac", "three.flac"):
        _add_track(factory, media, name, name.encode())
    output = tmp_path / "manifest.jsonl"
    assert _run(factory, output, media)["status"] == "completed"
    complete_text = output.read_text(encoding="utf-8")

    stopped = _run(factory, output, media, max_tracks=1)
    assert stopped["status"] == "partial"
    assert output.read_text(encoding="utf-8") == complete_text
    assert (tmp_path / "manifest.jsonl.partial").exists()
    assert (tmp_path / "manifest.jsonl.checkpoint.json").exists()

    resumed = _run(factory, output, media, resume=True)
    assert resumed["status"] == "completed"
    assert [e["path"] for e in _entries(output)] == ["one.flac", "two.flac", "three.flac"]
    assert not (tmp_path / "manifest.jsonl.checkpoint.json").exists()


def test_time_bound_stops_before_first_track(factory, media, tmp_path):
    _add_track(factory, media, "one.flac", b"one")
    output = tmp_path / "manifest.jsonl"
    result = _run(factory, output, media, max_seconds=0)
    assert result["status"] == "partial"
    assert result["processed"] == 0
    assert not output.exists()


def test_diff_moved_changed_added_removed(factory, media, tmp_path):
    _add_track(factory, media, "move-me.flac", b"same-content")
    _add_track(factory, media, "change-me.flac", b"before")
    _add_track(factory, media, "remove-me.flac", b"gone")
    previous = tmp_path / "previous.jsonl"
    assert _run(factory, previous, media)["status"] == "completed"

    (media / "move-me.flac").rename(media / "moved.flac")
    (media / "change-me.flac").write_bytes(b"after")
    _add_track(factory, media, "new.flac", b"new")
    with factory.begin() as session:
        session.query(Track).filter_by(file_path=str(media / "move-me.flac")).update(
            {Track.file_path: str(media / "moved.flac")}
        )
        session.query(Track).filter_by(file_path=str(media / "remove-me.flac")).delete()

    current = tmp_path / "current.jsonl"
    assert _run(factory, current, media)["status"] == "completed"
    diff = diff_manifests(previous, current)
    assert diff["moved"] == [
        {
            "from": "move-me.flac",
            "to": "moved.flac",
            "sha256": compute_sha256(str(media / "moved.flac")),
        }
    ]
    assert diff["changed"] == ["change-me.flac"]
    assert diff["added"] == ["new.flac"]
    assert diff["removed_or_missing"] == ["remove-me.flac"]


def test_main_exit_codes_and_diff_json(factory, media, tmp_path, capsys):
    _add_track(factory, media, "one.flac", b"one")
    _add_track(factory, media, "two.flac", b"two")
    output = tmp_path / "manifest.jsonl"

    code = main(
        ["--output", str(output), "--max-tracks", "1"],
        session_factory=factory.begin,
        media_root=media,
    )
    assert code == 3
    assert not output.exists()

    code = main(
        ["--output", str(output), "--resume"],
        session_factory=factory.begin,
        media_root=media,
    )
    assert code == 0
    capsys.readouterr()

    previous = output.read_text(encoding="utf-8")
    out2 = tmp_path / "second.jsonl"
    code = main(
        ["--output", str(out2), "--diff", str(output)],
        session_factory=factory.begin,
        media_root=media,
    )
    assert code == 0
    diff = json.loads(capsys.readouterr().out)
    assert diff == {"added": [], "changed": [], "moved": [], "removed_or_missing": []}
    assert out2.read_text(encoding="utf-8") == previous
