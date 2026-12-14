"""Wave 3 discover-weekly tests (SPEC.md §W3 T21–T23).

All HTTP is faked via a stub session; resolution logic is exercised against
the in-memory SQLite fixture DB.
"""

from __future__ import annotations

import pytest

from src.discovery.discover_weekly import DiscoverWeekly
from src.models import LbRecommendation, Track
from tests.conftest import _make_track


JSPF = {
    "title": "Weekly Exploration Sunday, 23 August 2026",
    "track": [
        {
            "identifier": ["https://musicbrainz.org/recording/11111111-1111-1111-1111-111111111111"],
            "title": "Known MBID Hit",
            "creator": "",
            "duration": 200000,
            "extension": {
                "https://musicbrainz.org/doc/jspf#playlist": {
                    "artists": [{"artist": {"name": "Alpha"}, "joinphrase": ""}],
                }
            },
        },
        {
            "identifier": ["https://musicbrainz.org/recording/22222222-2222-2222-2222-222222222222"],
            "title": "Only Fuzzy Match",
            "creator": "Bravo",
            "duration": 180000,
        },
        {
            "identifier": ["https://musicbrainz.org/recording/33333333-3333-3333-3333-333333333333"],
            "title": "Brand New Discovery",
            "creator": "Charlie",
            "duration": 195000,
        },
    ],
}

# Real ListenBrainz shape (verified live 2026-12-13): top-level "playlists",
# identifier nested inside each playlist object. No "payload" wrapper.
PLAYLIST_LIST = {
    "count": 2,
    "offset": 0,
    "playlist_count": 2,
    "playlists": [
        {
            "playlist": {
                "title": JSPF["title"],
                "identifier": "https://api.listenbrainz.org/1/playlist/aaaa1111-1111-1111-1111-111111111111",
            },
        },
        {"playlist": {"title": "Unrelated mixtape", "identifier": "x"}},
    ],
}


class _StubHTTP:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url, timeout=None):
        self.calls.append(url)
        for pattern, payload in self.responses.items():
            if pattern in url:
                return _Resp(200, payload)
        return _Resp(404, {})


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


@pytest.fixture()
def seeded(session):
    """Track that matches entry #1 by exact MBID (downloaded)."""
    t = _make_track(
        session,
        "spotify:track:dw1",
        status="downloaded",
        title="Known MBID Hit",
        artist="Alpha",
        duration_ms=201000,
        mb_recording_id="11111111-1111-1111-1111-111111111111",
        file_path="Y:/music/a.mp3",
    )
    return t


@pytest.fixture()
def dwe(session, seeded):
    http = _StubHTTP({
        # Order matters: createdfor must match before the generic /playlists key.
        "/playlists/createdfor": PLAYLIST_LIST,
        "/playlists": {"playlists": []},
        "/playlist/aaaa1111": {"playlist": JSPF},
    })
    dwe_engine = DiscoverWeekly(username="qa_user", http_session=http)
    return dwe_engine


class _HtmlChallengeResp:
    status_code = 200
    headers = {"Content-Type": "text/html; charset=utf-8"}
    text = "<!DOCTYPE html><title>Verifying your browser</title>"

    def json(self):
        raise ValueError("No JSON")


class _ChallengeThenStub:
    def __init__(self, stub):
        self.stub = stub
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        if self.calls == 1:
            return _HtmlChallengeResp()
        return self.stub.get(url, timeout=timeout)


def test_get_retries_browser_challenge_then_succeeds(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))
    http = _ChallengeThenStub(_StubHTTP({"/playlists": {"playlists": []}}))
    dwe = DiscoverWeekly(username="qa_user", http_session=http)

    result = dwe._get("https://api.listenbrainz.org/1/user/qa_user/playlists")

    assert result == {"playlists": []}
    assert http.calls == 2
    assert sleeps == [15.0]


def test_get_persistent_browser_challenge_raises(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))

    class AlwaysHtml:
        def __init__(self):
            self.calls = 0

        def get(self, url, timeout=None):
            self.calls += 1
            return _HtmlChallengeResp()

    http = AlwaysHtml()
    dwe = DiscoverWeekly(username="qa_user", http_session=http)

    with pytest.raises(RuntimeError, match="browser challenge persisted"):
        dwe._get("https://api.listenbrainz.org/1/user/qa_user/playlists")

    assert http.calls == 6
    assert sleeps == [15.0, 30.0, 60.0, 120.0, 120.0]
    assert dwe._rl.is_healthy("listenbrainz")


def test_find_weekly_playlists_filters_and_extracts_mbid(dwe):
    found = dwe.find_weekly_playlists()
    assert len(found) == 1
    assert found[0]["kind"] == "weekly_exploration"
    assert found[0]["mbid"] == "aaaa1111-1111-1111-1111-111111111111"


def test_run_resolves_queues_and_exports(session, tmp_path, monkeypatch, seeded):
    # Second library track matching entry #2 via artist+title+duration
    _make_track(
        session,
        "spotify:track:dw2",
        status="downloaded",
        title="Only Fuzzy Match",
        artist="Bravo",
        duration_ms=181000,
        file_path="Y:/music/b.mp3",
    )
    # Keep the synthetic-ingest path offline (no real MusicBrainz call)
    from src.discovery.listenbrainz import ListenBrainzDiscovery

    monkeypatch.setattr(ListenBrainzDiscovery, "_fetch_mb_metadata", lambda self, mbid: None)
    monkeypatch.setattr("src.core.config.PLAYLISTS_EXPORT_DIR", str(tmp_path))
    http = _StubHTTP({
        # Order matters: createdfor must match before the generic /playlists key.
        "/playlists/createdfor": PLAYLIST_LIST,
        "/playlists": {"playlists": []},
        "/playlist/aaaa1111": {"playlist": JSPF},
    })
    dwe = DiscoverWeekly(username="qa_user", http_session=http)
    lookup_calls = []
    build_lookup = DiscoverWeekly._downloaded_lookup

    def record_lookup(active_session):
        lookup_calls.append(active_session)
        return build_lookup(active_session)

    monkeypatch.setattr(DiscoverWeekly, "_downloaded_lookup", staticmethod(record_lookup))

    summary = dwe.run(session)

    pl = summary["playlists"][0]
    assert pl["entries"] == 3
    assert pl["resolved_local"] == 2          # exact MBID hit + fuzzy hit
    assert pl["queued_missing"] == 1          # synthetic track created
    assert lookup_calls == [session]

    # Synthetic track follows repo convention: uri `mb:{mbid}`, pending, MBID set
    synth = (
        session.query(Track)
        .filter(Track.mb_recording_id == "33333333-3333-3333-3333-333333333333")
        .first()
    )
    assert synth is not None
    assert synth.spotify_uri == "mb:33333333-3333-3333-3333-333333333333"
    assert synth.status == "pending"
    assert synth.title == "Brand New Discovery"

    rec = (
        session.query(LbRecommendation)
        .filter_by(recording_mbid="33333333-3333-3333-3333-333333333333")
        .first()
    )
    assert rec is not None and rec.kind == "weekly_exploration"

    m3u = summary["m3u_paths"][0]
    content = open(m3u, encoding="utf-8").read()
    assert content.startswith("#EXTM3U")


def test_fuzzy_match_requires_duration_within_5s(session, seeded):
    dwe = DiscoverWeekly(username="qa_user")
    hit = dwe._fuzzy_match(session, "known mbid hit", "ALPHA", 204_000)   # +3s OK
    assert hit is not None and hit.id == seeded.id

    miss = dwe._fuzzy_match(session, "known mbid hit", "Alpha", 250_000)  # +49s NO
    assert miss is None


def test_fuzzy_match_uses_prebuilt_lookup(session, seeded, monkeypatch):
    dwe = DiscoverWeekly(username="qa_user")
    lookup = dwe._downloaded_lookup(session)
    monkeypatch.setattr(dwe, "_downloaded_lookup", lambda _session: pytest.fail("unexpected lookup rebuild"))

    hit = dwe._fuzzy_match(session, "Known MBID Hit", "Alpha", 201_000, lookup)

    assert hit is not None and hit.id == seeded.id


def test_blocked_tracks_never_resolve(session, seeded):
    seeded.blocked = True
    session.flush()

    dwe = DiscoverWeekly(username="qa_user")
    resolved = dwe._resolve_local(
        session,
        "11111111-1111-1111-1111-111111111111",
        "Known MBID Hit", "Alpha", 201000,
    )
    assert resolved is None or resolved.blocked is False


class _StubSpotify:
    """Minimal SpotifyScraper surface used by weekly discovery."""

    def __init__(self, playlists, tracks=None):
        self.playlists = playlists
        self.tracks = tracks or []

    def get_all_playlists(self):
        return self.playlists

    def get_playlist_tracks(self, playlist_id, offset=0):
        return self.tracks

    def _extract_track_data(self, item):
        track = item.get("track") or {}
        if not track.get("id"):
            return None
        return {
            "spotify_uri": track["uri"],
            "spotify_id": track["id"],
            "title": track.get("name", ""),
            "artist": (track.get("artists") or [{}])[0].get("name", ""),
            "duration_ms": track.get("duration_ms"),
        }

    def _get_or_create_source(self, session, spotify_id, name, source_type):
        from src.models import Source

        source = session.query(Source).filter_by(spotify_id=spotify_id).first()
        if source is None:
            source = Source(
                spotify_id=spotify_id, name=name,
                source_type=source_type, track_count=0,
            )
            session.add(source)
            session.flush()
        return source

    def _upsert_tracks(self, session, raw_items, source):
        from src.models import Track

        added = 0
        for item in raw_items:
            data = self._extract_track_data(item)
            if not data:
                continue
            if session.query(Track).filter_by(spotify_uri=data["spotify_uri"]).first():
                continue
            session.add(Track(
                spotify_uri=data["spotify_uri"],
                title=data["title"], artist=data["artist"],
                duration_ms=data["duration_ms"], status="pending",
                cover_art_source="none",
            ))
            added += 1
        session.flush()
        return added

    def _update_source(self, session, source, snapshot_id, track_count):
        source.track_count = track_count
        session.flush()


def test_find_spotify_playlists_latest_per_kind():
    playlists = [
        {"id": "old-exp", "name": "Weekly Exploration for bryanseah234, week of 2026-10-12 Mon"},
        {"id": "new-exp", "name": "Weekly Exploration for bryanseah234, week of 2026-11-09 Mon"},
        {"id": "jams", "name": "Weekly Jams for bryanseah234, week of 2026-09-14 Mon"},
        {"id": "daily", "name": "Daily Jams for bryanseah234, 2026-11-30 Mon"},
        {"id": "other", "name": "Unrelated mixtape"},
    ]
    found = DiscoverWeekly(spotify_scraper=_StubSpotify(playlists)).find_spotify_playlists()

    assert [p["kind"] for p in found] == ["daily_jams", "weekly_exploration", "weekly_jams"]
    assert found[0]["spotify_id"] == "daily"
    assert found[1]["spotify_id"] == "new-exp"


def test_find_spotify_playlists_empty_feed():
    assert DiscoverWeekly(spotify_scraper=_StubSpotify([])).find_spotify_playlists() == []


def test_process_spotify_playlist_queues_and_exports(session, seeded, tmp_path, monkeypatch):
    from src.models import Source, Track

    monkeypatch.setattr("src.core.config.PLAYLISTS_EXPORT_DIR", str(tmp_path))
    tracks = [
        {"track": {"id": "dw1", "uri": "spotify:track:dw1", "name": "Known MBID Hit",
                   "artists": [{"name": "Alpha"}], "duration_ms": 201000}},
        {"track": {"id": "dw2", "uri": "spotify:track:dw2", "name": "Brand New Discovery",
                   "artists": [{"name": "Bravo"}], "duration_ms": 180000}},
    ]
    engine = DiscoverWeekly(spotify_scraper=_StubSpotify([], tracks))
    summary = engine.process_spotify_playlist(
        session,
        {"kind": "weekly_exploration", "title": "Weekly Exploration test", "spotify_id": "pl-1"},
    )

    assert summary["entries"] == 2
    assert summary["queued_missing"] >= 1
    assert summary["m3u_path"] and open(summary["m3u_path"]).read().startswith("#EXTM3U")
    assert session.query(Source).filter_by(spotify_id="pl-1").first() is not None
    assert session.query(Track).filter_by(spotify_uri="spotify:track:dw2").first() is not None







# ── A1: one downloaded-track lookup per run, newest LB playlist per kind ─────
class _NoDbSpotify(_StubSpotify):
    """Scraper stub whose upsert never touches `tracks`, so query counts
    measure DiscoverWeekly's own reads only."""

    def _upsert_tracks(self, session, raw_items, source):
        return 0


def _spotify_items(n, prefix="a1"):
    return [
        {"track": {"id": f"{prefix}{i}", "uri": f"spotify:track:{prefix}{i}",
                   "name": f"A1 Song {i}", "artists": [{"name": "A1 Artist"}],
                   "duration_ms": 200_000}}
        for i in range(n)
    ]


def test_process_spotify_playlist_reuses_lookup(engine, session, tmp_path, monkeypatch, query_counter):
    monkeypatch.setattr("src.core.config.PLAYLISTS_EXPORT_DIR", str(tmp_path))
    for i in range(10):  # half of the playlist is already on disk
        _make_track(session, f"spotify:track:a1{i}", status="downloaded",
                    title=f"A1 Song {i}", artist="A1 Artist", duration_ms=200_500,
                    file_path=f"Y:/music/a1_{i}.mp3")
    _make_track(session, "spotify:track:a1-blocked", status="downloaded",
                title="A1 Song 15", artist="A1 Artist", duration_ms=200_000,
                file_path="Y:/music/blocked.mp3", blocked=True)
    dw = DiscoverWeekly(spotify_scraper=_NoDbSpotify([], _spotify_items(20)))

    with query_counter(engine) as queries:
        summary = dw.process_spotify_playlist(
            session, {"kind": "daily_jams", "title": "Daily Jams A1", "spotify_id": "pl-a1"},
        )

    assert summary["entries"] == 20
    assert summary["resolved_local"] == 10, "blocked track must not resolve"
    track_reads = [q for q in queries if "FROM tracks" in q]
    assert len(track_reads) <= 2, f"{len(track_reads)} tracks queries for a 20-track playlist"


def test_run_shares_one_lookup_across_lb_and_spotify_playlists(session, seeded, tmp_path, monkeypatch):
    from src.discovery.listenbrainz import ListenBrainzDiscovery

    monkeypatch.setattr(ListenBrainzDiscovery, "_fetch_mb_metadata", lambda self, mbid: None)
    monkeypatch.setattr("src.core.config.PLAYLISTS_EXPORT_DIR", str(tmp_path))
    http = _StubHTTP({
        "/playlists/createdfor": PLAYLIST_LIST,
        "/playlists": {"playlists": []},
        "/playlist/aaaa1111": {"playlist": JSPF},
    })
    spotify = _NoDbSpotify(
        [{"id": "d1", "name": "Daily Jams for u, 2026-11-30 Mon"},
         {"id": "w1", "name": "Weekly Jams for u, week of 2026-11-23 Mon"}],
        _spotify_items(3, prefix="share"),
    )
    dw = DiscoverWeekly(username="qa_user", http_session=http, spotify_scraper=spotify)
    calls = []
    build = DiscoverWeekly._downloaded_lookup

    def record(active_session):
        calls.append(active_session)
        return build(active_session)

    monkeypatch.setattr(DiscoverWeekly, "_downloaded_lookup", staticmethod(record))

    summary = dw.run(session)

    assert len(summary["playlists"]) == 3
    assert calls == [session], "one lookup shared by every playlist in the run"


def _lb_item(title, mbid_suffix):
    return {"playlist": {"title": title,
            "identifier": f"https://api.listenbrainz.org/1/playlist/{mbid_suffix}-1111-1111-1111-111111111111"}}


def test_find_weekly_playlists_prefers_latest_date(session):
    own = {"playlists": [
        _lb_item("Weekly Exploration for u, week of 2026-10-01 Thu", "aaaa0001"),
        _lb_item("Weekly Exploration (no date at all)", "aaaa0002"),
        _lb_item("Weekly Jams for u, week of 2026-09-14 Mon", "bbbb0001"),
    ]}
    createdfor = {"playlists": [
        _lb_item("Weekly Exploration for u, week of 2026-11-30 Mon", "aaaa0003"),
        _lb_item("Weekly Jams for u, week of 2026-11-23 Mon", "bbbb0002"),
        _lb_item("Daily Jams for u, 2026-12-11 Fri", "dddd0001"),
    ]}
    http = _StubHTTP({"/playlists/createdfor": createdfor, "/playlists": own})

    found = {p["kind"]: p for p in DiscoverWeekly(username="u", http_session=http).find_weekly_playlists()}

    assert found["weekly_exploration"]["title"].endswith("2026-11-30 Mon")
    assert found["weekly_exploration"]["mbid"].startswith("aaaa0003")
    assert found["weekly_jams"]["title"].endswith("2026-11-23 Mon")
    assert found["daily_jams"]["mbid"].startswith("dddd0001")


def test_find_weekly_playlists_undated_titles_keep_feed_order(session):
    own = {"playlists": [
        _lb_item("Weekly Exploration first undated", "cccc0001"),
        _lb_item("Weekly Exploration second undated", "cccc0002"),
    ]}
    http = _StubHTTP({"/playlists/createdfor": {"playlists": []}, "/playlists": own})

    found = DiscoverWeekly(username="u", http_session=http).find_weekly_playlists()

    assert [p["mbid"][:8] for p in found] == ["cccc0001"]
