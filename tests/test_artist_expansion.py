"""Artist/discography expansion bounds (T4).

Backlog math 2026-12-19: ingestion ~12k tracks/day vs ~2.4k downloads/day, so
expansion must be bounded and deduplicated, and the cap must apply to NEW
artists (the old code capped first, then filtered already-expanded ones).
"""
import pytest


class TestPlanArtistExpansion:
    @pytest.mark.parametrize(
        "names,existing,cap,expected",
        [
            (["A", "B"], set(), 10, ["A", "B"]),
            (["A", "B"], {"a"}, 10, ["B"]),
            (["A", "a", "B"], set(), 10, ["A", "B"]),
            (["A", "B", "C"], set(), 2, ["A", "B"]),
            (["  A  ", ""], set(), 10, ["  A  "]),
            (["A", "B"], set(), 0, []),
            ([], set(), 10, []),
        ],
    )
    def test_plan(self, names, existing, cap, expected):
        from src.core.jobs.discovery import _plan_artist_expansion

        assert _plan_artist_expansion(names, existing, cap) == expected


class TestAlbumDedupeAndCap:
    def _scraper(self, monkeypatch, albums):
        from src.ingestion.scraper import SpotifyScraper

        sc = SpotifyScraper.__new__(SpotifyScraper)
        seen = []
        monkeypatch.setattr(sc, "get_artist_albums", lambda *_a, **_k: albums)
        monkeypatch.setattr(sc, "_album_to_track_items",
                            lambda alb: seen.append(alb.get("id") or alb.get("name")) or [])
        monkeypatch.setattr(sc, "_get_or_create_source", lambda *_a, **_k: object())
        monkeypatch.setattr(sc, "_update_source", lambda *_a, **_k: None)
        monkeypatch.setattr(sc, "_upsert_tracks", lambda *_a, **_k: 0)
        return sc, seen

    def test_dedupes_albums(self, monkeypatch):
        sc, seen = self._scraper(monkeypatch, [{"id": "a1"}, {"id": "a1"}, {"id": "a2"}])
        sc.expand_artist_discography(None, "artist1", "Artist")
        assert seen == ["a1", "a2"]

    def test_caps_albums_per_run(self, monkeypatch):
        sc, seen = self._scraper(monkeypatch, [{"id": "a1"}, {"id": "a2"}, {"id": "a3"}])
        sc.expand_artist_discography(None, "artist1", "Artist", max_albums=2)
        assert seen == ["a1", "a2"]

    def test_album_without_id_kept(self, monkeypatch):
        sc, seen = self._scraper(monkeypatch, [{"name": "n1"}, {"name": "n1"}])
        sc.expand_artist_discography(None, "artist1", "Artist")
        assert len(seen) == 2
