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


# ── A2: dedupe metadata fetches, bound liked-artist expansion ────────────────

def test_incremental_sync_skips_meta_for_matching_snapshots(session, monkeypatch, query_counter) -> None:
    from unittest.mock import MagicMock

    for i in range(50):
        session.add(Source(
            spotify_id=f"pl-{i}", name=f"Playlist {i}",
            source_type=SourceType.PLAYLIST.value, snapshot_id=f"snap-{i}",
        ))
    session.commit()

    scraper = SpotifyScraper("test-client")
    scraper._sp = MagicMock()
    listing = [
        {"id": f"pl-{i}", "name": f"Playlist {i}",
         "snapshot_id": "snap-changed" if i == 0 else f"snap-{i}"}
        for i in range(50)
    ]
    monkeypatch.setattr(scraper, "get_all_playlists", lambda: listing)
    snaps = {pl["id"]: pl["snapshot_id"] for pl in listing}
    scraper._sp.playlist.side_effect = lambda pid, fields=None: {"id": pid, "snapshot_id": snaps[pid]}
    fetched: list[str] = []
    monkeypatch.setattr(
        scraper, "get_playlist_tracks",
        lambda pid, offset=0: fetched.append(pid) or [],
    )
    monkeypatch.setattr(scraper, "get_liked_songs", lambda: [])

    session.expire_on_commit = False  # match src.db.get_session_factory()
    with query_counter(session.get_bind()) as queries:
        scraper.incremental_sync(session)

    assert scraper._sp.playlist.call_count == 0, "listing snapshot_ids must be trusted"
    assert fetched == ["pl-0"], "only the changed playlist is re-fetched"
    source_selects = [q for q in queries if q.lstrip().upper().startswith("SELECT") and "FROM sources" in q]
    assert len(source_selects) <= 5, f"{len(source_selects)} Source SELECTs (expected one bulk load)"


def test_liked_artists_expand_bounds_tracks_calls(session, monkeypatch) -> None:
    from unittest.mock import MagicMock
    from src.models import Track, track_sources

    liked = Source(spotify_id="liked_songs", name="Liked Songs", source_type=SourceType.LIKED.value)
    session.add(liked)
    session.flush()
    for i in range(300):
        t = Track(spotify_uri=f"spotify:track:la{i}", spotify_id=f"la{i}", title=f"S{i}",
                  artist=f"A{i}", status="pending")
        session.add(t)
        session.flush()
        session.execute(track_sources.insert().values(track_id=t.id, source_id=liked.id))
    session.commit()

    scraper = SpotifyScraper("test-client")
    scraper._sp = MagicMock()
    scraper._sp.tracks.side_effect = lambda ids: {"tracks": [
        {"id": tid, "artists": [{"id": f"art-{tid}", "name": f"Artist {tid}"}]} for tid in ids
    ]}
    monkeypatch.setattr(scraper, "expand_artist_discography", lambda *a, **kw: 0)

    result = scraper.liked_artists_expand(session, batch_size=5)

    assert result["artists_expanded"] == 5
    assert scraper._sp.tracks.call_count <= 5


def test_incremental_sync_does_not_hold_a_transaction_during_spotify_calls(session, monkeypatch) -> None:
    session.add(Source(spotify_id="pl-x", name="X", source_type=SourceType.PLAYLIST.value, snapshot_id="s"))
    session.commit()
    scraper = SpotifyScraper("test-client")
    seen: list[bool] = []

    def listing():
        seen.append(session.in_transaction())
        return [{"id": "pl-x", "name": "X", "snapshot_id": "s"}]

    monkeypatch.setattr(scraper, "get_all_playlists", listing)
    monkeypatch.setattr(scraper, "get_liked_songs", lambda: [])
    scraper.incremental_sync(session)
    assert seen == [False], "DB transaction left open across the /me/playlists call"
