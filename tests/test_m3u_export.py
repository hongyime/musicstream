"""Wave 3 m3u export tests (SPEC.md §W3 T15/T16, invariant V8)."""

from __future__ import annotations

from src.core import config
from tests.conftest import _make_source, _make_track


def _downloaded(session, uri, title, artist, path, **kw):
    return _make_track(
        session,
        uri,
        status="downloaded",
        title=title,
        artist=artist,
        file_path=path,
        file_sha256="a" * 64,
        download_method="ytm",
        **kw,
    )


def test_export_writes_extm3u_with_entries(tmp_path, session):
    t1 = _downloaded(session, "spotify:track:m3u1", "Song A", "Artist A", str(tmp_path / "a.mp3"))
    t2 = _downloaded(session, "spotify:track:m3u2", "Song B", "Artist B", str(tmp_path / "b.mp3"))

    from src.discovery.m3u_export import export_playlist

    out = export_playlist(
        "Road Trip 2025",
        [
            (t1.file_path, t1.artist, t1.title, None),
            (t2.file_path, t2.artist, t2.title, 210_000),
        ],
        export_dir=str(tmp_path),
    )

    assert out is not None and out.exists()
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#EXTM3U"
    extinf = [line for line in lines if line.startswith("#EXTINF")]
    assert len(extinf) == 2
    assert "Artist A - Song A" in extinf[0]
    assert "210" in extinf[1]  # duration seconds
    assert str(tmp_path / "a.mp3") in lines


def test_export_sanitizes_unsafe_names(tmp_path):
    from src.discovery.m3u_export import export_playlist

    out = export_playlist('AC/DC: "Best" <Hits>?', [], export_dir=str(tmp_path))

    assert out is not None and out.exists()
    assert not any(ch in out.name for ch in '<>:"/\\|?*')


def test_export_returns_none_when_no_dir_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PLAYLISTS_EXPORT_DIR", None)
    from src.discovery.m3u_export import export_playlist

    assert export_playlist("Whatever", [], export_dir=None) is None


def test_backfill_exports_every_source_excluding_blocked(tmp_path, session):
    from src.discovery.m3u_export import backfill_all_playlists

    src = _make_source(session, "pl_w3_a", name="Mixed Bag")
    good = _downloaded(session, "spotify:track:m3u3", "Keep Me", "A", str(tmp_path / "keep.mp3"))
    blocked = _downloaded(
        session, "spotify:track:m3u4", "Drop Me", "B",
        str(tmp_path / "drop.mp3"), blocked=True,
    )
    _make_source(session, "pl_w3_b", name="Empty Playlist")
    src.tracks.extend([good, blocked])
    session.flush()

    results = backfill_all_playlists(session, export_dir=str(tmp_path))

    names = [p.name for p in results]
    assert any("Mixed Bag" in n for n in names)
    assert not any("Empty Playlist" in n for n in names), "sources w/o tracks are skipped"
    mixed = next(p for p in results if "Mixed Bag" in p.name)
    content = mixed.read_text(encoding="utf-8")
    assert "keep.mp3" in content
    assert "drop.mp3" not in content, "blocked tracks must not leak into exports (V7)"


def test_container_paths_translated_to_host(tmp_path, monkeypatch):
    """DB stores /media/... container paths; m3u must carry host paths."""
    from src.discovery.m3u_export import export_playlist

    monkeypatch.setattr(config, "MEDIA_DIR", "/media")
    monkeypatch.setattr(config, "EXTERNAL_MEDIA_DRIVE", "Y:/music")

    out = export_playlist(
        "Path Translation",
        [("/media/sombr/Album (2025)/01 - track.mp3", "sombr", "track", None)],
        export_dir=str(tmp_path),
    )

    content = out.read_text(encoding="utf-8")
    assert "Y:/music/sombr/Album (2025)/01 - track.mp3" in content
    assert "/media/" not in content.replace("Y:/music/", "")


def test_windows_path_normalization_regression(tmp_path, monkeypatch):
    """str(Path('/media')) == '\\media' on Windows — translation must survive."""
    from pathlib import Path as _P
    monkeypatch.setattr(config, "MEDIA_DIR", _P("/media"))
    monkeypatch.setattr(config, "EXTERNAL_MEDIA_DRIVE", "Y:/music")

    from src.discovery.m3u_export import _to_host_path
    assert _to_host_path("/media/sombr/x.mp3") == "Y:/music/sombr/x.mp3"


def test_weekly_export_uses_iso_year_at_new_year_boundary(tmp_path, session, monkeypatch):
    import src.discovery.m3u_export as m3u
    from datetime import datetime
    from src.models import LbRecommendation

    track = _downloaded(session, "spotify:track:iso", "Song", "Artist", str(tmp_path / "iso.mp3"))
    session.add(LbRecommendation(
        recording_mbid="iso-week", track_id=track.id, status="ingested",
        fetched_at=datetime(2020, 12, 28, tzinfo=__import__("datetime").timezone.utc),
    ))
    session.flush()

    class BoundaryDateTime:
        @staticmethod
        def now(tz=None):
            assert tz is __import__("datetime").timezone.utc
            return datetime(2021, 1, 1)

        @staticmethod
        def fromisocalendar(year, week, day):
            assert (year, week, day) == (2020, 53, 1)
            return datetime.fromisocalendar(year, week, day)

    monkeypatch.setattr(m3u, "dt", BoundaryDateTime)
    assert m3u.export_weekly_discovery(session, str(tmp_path)) is not None


# ── A3: POSIX drive-letter guard + Navidrome .nsp export ────────────────────

def test_windows_drive_export_dir_is_ignored_on_posix(tmp_path, monkeypatch):
    import os
    from src.discovery import m3u_export

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "PLAYLISTS_EXPORT_DIR", "Y:/playlists")
    monkeypatch.setattr(config, "EXTERNAL_MEDIA_DRIVE", "Y:/music")
    monkeypatch.setattr(config, "MEDIA_DIR", "/media")

    assert m3u_export.export_playlist("Weekly", [("/media/a/b.mp3", "A", "B", 1000)]) is None
    assert list(tmp_path.iterdir()) == [], "must not create a relative 'Y:' directory"
    # Host-path mapping for m3u entries is unaffected by the guard.
    assert m3u_export._to_host_path("/media/a/b.mp3") == "Y:/music/a/b.mp3"


def test_export_nsp_writes_utf8_smart_playlist(tmp_path):
    import json
    from src.discovery.m3u_export import export_nsp

    out = export_nsp("週間 Mix", [("/m/1.mp3", "宇多田ヒカル", "First Love", 1000),
                                  ("/m/2.mp3", "Band", 'Quote "x"', None)], export_dir=str(tmp_path))
    raw = out.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    doc = json.loads(raw.decode("utf-8"))
    assert out.name == "週間 Mix.nsp"
    assert doc["name"] == "週間 Mix"
    assert {"all": [{"is": {"title": "First Love"}}, {"is": {"artist": "宇多田ヒカル"}}]} in doc["any"]
    assert len(doc["any"]) == 2


def test_nsp_written_beside_m3u_only_when_enabled(tmp_path, monkeypatch):
    from src.discovery.m3u_export import export_playlist

    entries = [("/m/1.mp3", "A", "T", 1000)]
    monkeypatch.delenv("EXPORT_NSP", raising=False)
    export_playlist("P", entries, export_dir=str(tmp_path))
    assert not (tmp_path / "P.nsp").exists()
    monkeypatch.setenv("EXPORT_NSP", "true")
    export_playlist("P", entries, export_dir=str(tmp_path))
    assert (tmp_path / "P.nsp").exists() and (tmp_path / "P.m3u").exists()
