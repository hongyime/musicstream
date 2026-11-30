"""Incremental sync must register Spotify playlists added since the last backfill."""
from __future__ import annotations

from src.ingestion.scraper import SpotifyScraper
from src.models import Source, SourceType


def _item(uri: str, name: str, artist: str, duration_ms: int) -> dict:
    return {
        "track": {
            "id": uri.split(":")[-1],
            "uri": uri,
            "name": name,
            "artists": [{"name": artist}],
            "album": {"name": "Album", "release_date": "2026-01-01", "images": []},
            "duration_ms": duration_ms,
            "external_ids": {},
        }
    }


def test_incremental_sync_adds_new_playlist_source(session, monkeypatch) -> None:
    scraper = SpotifyScraper("test-client")
    monkeypatch.setattr(scraper, "get_all_playlists", lambda: [
        {
            "id": "new-weekly",
            "name": "Weekly Exploration for bryanseah234, week of 2026-11-09 Mon",
            "snapshot_id": "snap-new",
        }
    ])
    monkeypatch.setattr(scraper, "_get_playlist_meta", lambda _pid: {"snapshot_id": "snap-new"})
    monkeypatch.setattr(
        scraper, "get_playlist_tracks",
        lambda _pid, offset=0: [_item("spotify:track:new1", "New Song", "Artist", 180000)],
    )
    monkeypatch.setattr(scraper, "get_liked_songs", lambda: [])

    added = scraper.incremental_sync(session)

    assert added >= 1
    source = session.query(Source).filter_by(spotify_id="new-weekly").first()
    assert source is not None
    assert source.source_type == SourceType.PLAYLIST.value
    assert source.track_count == 1


def test_incremental_sync_updates_renamed_playlist(session, monkeypatch) -> None:
    session.add(Source(
        spotify_id="renamed",
        name="Weekly Exploration for bryanseah234, week of 2026-05-11 Mon",
        source_type=SourceType.PLAYLIST.value,
        track_count=1,
    ))
    session.commit()

    scraper = SpotifyScraper("test-client")
    monkeypatch.setattr(scraper, "get_all_playlists", lambda: [{
        "id": "renamed",
        "name": "Weekly Exploration for bryanseah234, week of 2026-10-12 Mon",
    }])
    monkeypatch.setattr(scraper, "_get_playlist_meta", lambda _pid: {"snapshot_id": "same"})
    monkeypatch.setattr(scraper, "get_playlist_tracks", lambda _pid, offset=0: [])
    monkeypatch.setattr(scraper, "get_liked_songs", lambda: [])

    scraper.incremental_sync(session)

    source = session.query(Source).filter_by(spotify_id="renamed").first()
    assert source.name.endswith("2026-10-12 Mon")
