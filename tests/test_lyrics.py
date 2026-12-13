"""D: zero-cost synced-lyrics enrichment from LRCLIB (non-fatal, opt-in)."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from tests.audio_fixtures import write_mp3

SYNCED = "[00:01.00] hello\n[00:02.50] wörld"
PLAIN = "hello\nwörld"


def _track(**kw):
    base = dict(id=1, title="Song", artist="Band", album="LP", duration_ms=10_000,
                file_sha256=None, file_size_bytes=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _response(status=200, payload=None, json_error=False):
    resp = MagicMock(status_code=status)
    if json_error:
        resp.json.side_effect = ValueError("not json")
    else:
        resp.json.return_value = payload
    return resp


@pytest.fixture
def mp3(tmp_path):
    return write_mp3(tmp_path / "01 - Song.mp3", seconds=10, title="Song", artist="Band")


@pytest.fixture
def fetcher_factory():
    from src.ingestion.lyrics import LyricsFetcher

    def make(response=None, error=None, responses=None):
        http = MagicMock()
        if error is not None:
            http.get.side_effect = error
        elif responses is not None:
            http.get.side_effect = responses
        else:
            http.get.return_value = response
        limiter = MagicMock()
        limiter.observe_call.side_effect = lambda p, cb, *a, enforce=False, **k: cb(*a, **k)
        return LyricsFetcher(http=http, enabled=True, limiter=limiter), http
    return make


def _uslt(path):
    from mutagen.id3 import ID3
    frames = ID3(str(path)).getall("USLT")
    return frames[0].text if frames else None


def test_synced_lyrics_write_lrc_sidecar_and_uslt(mp3, fetcher_factory):
    fetcher, http = fetcher_factory(_response(200, {"syncedLyrics": SYNCED, "plainLyrics": PLAIN}))
    track = _track()
    assert fetcher.enrich(str(mp3), track) == "synced"
    lrc = mp3.with_suffix(".lrc")
    assert lrc.read_text(encoding="utf-8") == SYNCED
    assert _uslt(mp3) == PLAIN
    # Embedding changed the bytes: the integrity hash must follow.
    assert track.file_sha256 == hashlib.sha256(mp3.read_bytes()).hexdigest()
    assert track.file_size_bytes == mp3.stat().st_size
    params = http.get.call_args.kwargs["params"]
    assert params["track_name"] == "Song" and params["artist_name"] == "Band"
    assert params["duration"] == 10
    assert http.get.call_args.kwargs["timeout"] == 10


def test_plain_only_embeds_without_lrc(mp3, fetcher_factory):
    fetcher, _ = fetcher_factory(_response(200, {"syncedLyrics": None, "plainLyrics": PLAIN}))
    assert fetcher.enrich(str(mp3), _track()) == "plain"
    assert not mp3.with_suffix(".lrc").exists()
    assert _uslt(mp3) == PLAIN


@pytest.mark.parametrize("kind,kwargs", [
    ("miss", {"responses": [_response(404, {"message": "not found"}), _response(200, [])]}),
    ("error", {"error": requests.Timeout("slow")}),
    ("error", {"response": _response(200, json_error=True)}),
])
def test_failures_are_non_fatal_and_leave_file_untouched(mp3, fetcher_factory, kind, kwargs):
    before = mp3.read_bytes()
    fetcher, _ = fetcher_factory(**kwargs)
    track = _track()
    assert fetcher.enrich(str(mp3), track) == kind
    assert mp3.read_bytes() == before
    assert not mp3.with_suffix(".lrc").exists()
    assert track.file_sha256 is None


def test_disabled_by_default_makes_no_http_calls(mp3, monkeypatch):
    from src.ingestion.lyrics import LyricsFetcher

    monkeypatch.delenv("ENABLE_LYRICS", raising=False)
    http = MagicMock()
    assert LyricsFetcher(http=http).enrich(str(mp3), _track()) == "disabled"
    http.get.assert_not_called()


def test_lrclib_provider_is_rate_limited():
    from src.rate_limiter import _DEFAULT_PROVIDER_CONFIGS

    assert "lrclib" in _DEFAULT_PROVIDER_CONFIGS


def test_search_fallback_picks_duration_matched_synced_row(mp3, fetcher_factory):
    rows = [
        {"duration": 300, "syncedLyrics": "[00:01.00] wrong", "plainLyrics": "wrong"},
        {"duration": 11, "syncedLyrics": None, "plainLyrics": "close but plain"},
        {"duration": 9, "syncedLyrics": SYNCED, "plainLyrics": PLAIN},
    ]
    fetcher, http = fetcher_factory(responses=[_response(404, {}), _response(200, rows)])
    assert fetcher.enrich(str(mp3), _track()) == "synced"
    assert mp3.with_suffix(".lrc").read_text(encoding="utf-8") == SYNCED
    assert http.get.call_args_list[1].args[0].endswith("/api/search")
