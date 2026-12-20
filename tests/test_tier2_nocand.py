"""Tier2 no_candidates emission at the real exit paths.

The classifier is unit-tested in test_score_youtube_candidate.py; this file
proves _tier2_ytdlp_ytm actually emits the intended class from the search
plumbing, including the duration-filtered-empty case (all candidates had an
unknown duration) and the provider-returned-results-but-none-scored case.
"""
import logging

from src.ingestion.downloader import DownloadOrchestrator
from src.ingestion.tiers import ytdlp as tier_mod
from tests.conftest import _make_track


class _FakeLimiter:
    def acquire(self, *_a, **_k):
        return object()

    def complete(self, *_a, **_k):
        pass


def _orch():
    orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
    orch._fail_tls.fail_reason = None
    orch._provider_limiter_instance = lambda: _FakeLimiter()
    orch._score_youtube_candidate = lambda _info, _track: 100
    return orch


def _patch_search(monkeypatch, results):
    monkeypatch.setattr(tier_mod, "YTMUSICAPI_AVAILABLE", True)
    monkeypatch.setattr(tier_mod.os.path, "exists", lambda _p: True)
    monkeypatch.setattr(tier_mod.os.path, "getsize", lambda _p: 100)

    class FakeYTM:
        def search(self, query=None, filter=None, limit=None):
            return results if filter == "songs" else []

    monkeypatch.setattr(tier_mod, "YTMusic", FakeYTM)


def _run(session, monkeypatch, caplog, results):
    track = _make_track(session, "spotify:track:t2_nocand", duration_ms=180000)
    _patch_search(monkeypatch, results)
    with caplog.at_level(logging.INFO):
        assert _orch()._tier2_ytdlp_ytm(track) is None
    return caplog.text


def test_duration_filtered_empty_logs_all_rejected_duration(session, monkeypatch, caplog):
    text = _run(session, monkeypatch, caplog,
                [{"videoId": "v1", "title": "T", "artists": [{"name": "A"}]}])
    assert "tier2_nocand class=all_rejected_duration" in text


def test_results_without_video_id_log_rejected_other(session, monkeypatch, caplog):
    text = _run(session, monkeypatch, caplog, [{"title": "no id"}, {"title": "also no id"}])
    assert "tier2_nocand class=all_rejected_other" in text
    assert "searched=2" in text
