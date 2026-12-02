"""Serialized-output locking (snapshot regression).

Guards exact serializer output so format changes are explicit. Update snapshots
deliberately with `pytest --snapshot-update`.
"""
from __future__ import annotations

from pathlib import Path

from syrupy.assertion import SnapshotAssertion

from src.core import config
from src.discovery.m3u_export import export_playlist
from src.ingestion.downloader import DownloadOrchestrator


def test_build_mp3_opts_snapshot(
    snapshot: SnapshotAssertion, tmp_path: Path, monkeypatch
) -> None:
    # cookies.txt is CWD-relative and gitignored; provide one so the snapshot
    # does not depend on the operator's checkout (CI has none).
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cookies.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
    opts = orch._build_mp3_opts("/tmp/test")
    cookiefile = opts.pop("cookiefile", None)
    assert isinstance(cookiefile, str) and cookiefile.endswith(".txt")
    assert opts == snapshot


def test_m3u_export_snapshot(
    tmp_path: Path, snapshot: SnapshotAssertion, monkeypatch
) -> None:
    monkeypatch.setattr(config, "MEDIA_DIR", "/media", raising=False)
    monkeypatch.setattr(config, "EXTERNAL_MEDIA_DRIVE", "Y:/music", raising=False)
    entries = [
        ("/media/Artist/Album (2020)/01 - Title.mp3", "Artist", "Title", 210000),
        ("/media/Artist/Album (2020)/02 - Other.mp3", "Artist", "Other", None),
    ]
    target = export_playlist("My Playlist", entries, export_dir=str(tmp_path))
    assert target is not None
    assert target.read_text(encoding="utf-8") == snapshot
