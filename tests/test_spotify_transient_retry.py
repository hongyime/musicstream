"""A single Spotify read timeout must not fail a whole sync (2026-12-03 soak)."""
from __future__ import annotations

import pytest
import requests

from src.ingestion.scraper import SpotifyScraper


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import time as _time
    monkeypatch.setattr(_time, "sleep", lambda s: None)


def _flaky(failures, exc):
    calls = {"n": 0}

    def call(*a, **k):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise exc
        return {"items": [], "next": None}

    return call, calls


@pytest.mark.parametrize("exc", [
    requests.exceptions.ReadTimeout("Read timed out. (read timeout=5)"),
    requests.exceptions.ConnectionError("Connection reset by peer"),
])
def test_transient_network_errors_are_retried(exc):
    s = SpotifyScraper("test-client")
    call, calls = _flaky(2, exc)
    assert s._spotify_call(call) == {"items": [], "next": None}
    assert calls["n"] == 3


def test_persistent_network_errors_still_raise_after_bounded_retries():
    s = SpotifyScraper("test-client")
    call, calls = _flaky(99, requests.exceptions.ReadTimeout("still down"))
    with pytest.raises(requests.exceptions.ReadTimeout):
        s._spotify_call(call)
    assert calls["n"] == 3


def test_non_network_errors_are_not_retried():
    s = SpotifyScraper("test-client")
    call, calls = _flaky(1, ValueError("bad payload"))
    with pytest.raises(ValueError):
        s._spotify_call(call)
    assert calls["n"] == 1


def test_spotify_client_and_auth_manager_have_finite_timeouts(monkeypatch):
    from unittest.mock import MagicMock

    import src.ingestion.scraper as scraper
    from src.core.config import SPOTIFY_HTTP_TIMEOUT_SECONDS

    auth_manager = MagicMock()
    auth_manager.validate_token.return_value = {"access_token": "test"}
    monkeypatch.setattr(scraper, "SPOTIFY_CLIENT_SECRET", "")
    monkeypatch.setattr(scraper, "CacheFileHandler", MagicMock())
    auth_factory = MagicMock(return_value=auth_manager)
    monkeypatch.setattr(scraper, "SpotifyPKCE", auth_factory)
    spotify_factory = MagicMock()
    monkeypatch.setattr(scraper.spotipy, "Spotify", spotify_factory)

    client = SpotifyScraper("test-client")
    client.sp

    assert auth_factory.call_args.kwargs["requests_timeout"] == SPOTIFY_HTTP_TIMEOUT_SECONDS
    assert spotify_factory.call_args.kwargs["requests_timeout"] == SPOTIFY_HTTP_TIMEOUT_SECONDS
