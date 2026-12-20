"""Tier0 fake-stream seam: a broken stream fd must reset the session once.

Regression for the 2026-12-16..19 outage: after a ConnectionResetError every
librespot read raised [Errno 9] Bad file descriptor, but EBADF was classified as
a plain STREAM_ERROR, so librespot_session.reset_session() never ran and the
broken session singleton was reused for days (0/15,587 attempts on Dec 18).
"""
import errno
import os

import pytest

from src.ingestion.downloader import DownloadOrchestrator
from src.ingestion import librespot_session
from src.ingestion.tiers import librespot as tier_mod
from tests.conftest import _make_track


class _FakeInnerStream:
    def __init__(self, chunks=None, error=None):
        self._chunks = list(chunks or [])
        self._error = error

    def read(self, _n):
        if self._error is not None:
            raise self._error
        return self._chunks.pop(0) if self._chunks else b""


class _FakeInput:
    def __init__(self, inner):
        self._inner = inner

    def stream(self):
        return self._inner


class _FakeStream:
    def __init__(self, inner):
        self.input_stream = _FakeInput(inner)


def _stream(chunks=None, error=None):
    return _FakeStream(_FakeInnerStream(chunks, error))


class _FakePermit:
    pass


class _FakeLimiter:
    def acquire(self, *_a, **_k):
        return _FakePermit()

    def complete(self, *_a, **_k):
        pass


def _orch():
    orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
    orch._fail_tls.fail_reason = None
    orch._provider_limiter_instance = lambda: _FakeLimiter()
    return orch


@pytest.fixture
def seam(session, tmp_path, monkeypatch):
    track = _make_track(session, "spotify:track:t0_seam")
    monkeypatch.setattr(tier_mod, "LIBRESPOT_AVAILABLE", True)
    monkeypatch.setattr(tier_mod, "TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(tier_mod, "_get_librespot_session", lambda: object())
    resets = []
    monkeypatch.setattr(librespot_session, "reset_session", lambda: resets.append(1))
    return track, resets, monkeypatch


def test_ebadf_resets_session_once_and_next_track_streams(seam):
    track, resets, monkeypatch = seam
    streams = [_stream(error=OSError(errno.EBADF, "Bad file descriptor")),
               _stream(chunks=[b"x" * 2048, b""])]
    monkeypatch.setattr(librespot_session, "open_track_stream",
                        lambda _sess, _uri: streams.pop(0))

    orch = _orch()
    ogg_path, reason = orch._tier0_stream(track)
    assert ogg_path is None
    assert reason == "stream_error"
    assert resets == [1], "EBADF must reset the broken session exactly once"

    ogg_path, reason = orch._tier0_stream(track)
    assert reason is None
    assert ogg_path is not None and os.path.getsize(ogg_path) >= 1024
    assert resets == [1], "a healthy stream must not reset the session"


def test_connection_reset_also_resets_session(seam):
    track, resets, monkeypatch = seam
    monkeypatch.setattr(librespot_session, "open_track_stream",
                        lambda _sess, _uri: _stream(error=ConnectionResetError(errno.ECONNRESET, "reset")))
    orch = _orch()
    assert orch._tier0_stream(track)[1] == "stream_error"
    assert resets == [1]


def test_plain_stream_error_does_not_reset_session(seam):
    track, resets, monkeypatch = seam
    monkeypatch.setattr(librespot_session, "open_track_stream",
                        lambda _sess, _uri: _stream(error=OSError(errno.EIO, "i/o error")))
    orch = _orch()
    assert orch._tier0_stream(track)[1] == "stream_error"
    assert resets == [], "non-fd errors must not churn the session"
