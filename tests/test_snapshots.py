"""Serialized-output locking (snapshot regression).

Guards exact serializer output so format changes are explicit. Update snapshots
deliberately with `pytest --snapshot-update`.
"""
from __future__ import annotations

from pathlib import Path

from syrupy.assertion import SnapshotAssertion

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
