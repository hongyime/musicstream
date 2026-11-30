"""Property-based (Hypothesis) invariant tests on pure critical-path logic."""
from __future__ import annotations

from hypothesis import HealthCheck, given, settings, strategies as st

from src.discovery.m3u_export import _to_host_path, sanitize_playlist_name
from src.ingestion.downloader import DownloadOrchestrator
from src.ingestion.organiser import FileOrganiser
from src.models import Track
from src.scripts.backfill_musicbrainz import _ISRC_RE

_ORCH = DownloadOrchestrator.__new__(DownloadOrchestrator)
_ORG = FileOrganiser.__new__(FileOrganiser)
_FORBIDDEN = set('<>:"/\\|?*')

_settings = settings(max_examples=50, suppress_health_check=[HealthCheck.too_slow], deadline=None)


@_settings
@given(st.text())
def test_sanitize_never_emits_forbidden_and_bounded(name: str) -> None:
    out = _ORG._sanitize(name)
    assert len(out) <= 200
    assert not (_FORBIDDEN & set(out))
    assert not out.startswith((" ", ".")) and not out.endswith((" ", "."))
    assert _ORG._sanitize(out) == out  # idempotent


@_settings
@given(st.text())
def test_sanitize_playlist_name_safe_and_nonempty(name: str) -> None:
    out = sanitize_playlist_name(name)
    assert out != ""
    assert not (_FORBIDDEN & set(out))
    assert not out.startswith((" ", ".")) and not out.endswith((" ", "."))


@_settings
@given(st.text())
def test_to_host_path_returns_str(path: str) -> None:
    assert isinstance(_to_host_path(path), str)


@_settings
@given(st.text(min_size=0, max_size=64))
def test_isrc_regex_no_crash(value: str) -> None:
    assert _ISRC_RE.fullmatch(value) is None or len(value) == 12


def _track(duration_ms: int | None) -> Track:
    return Track(
        spotify_uri="spotify:track:x",
        spotify_id="x",
        title="Song",
        artist="Artist",
        duration_ms=duration_ms,
    )


@_settings
@given(
    artist=st.text(min_size=1, max_size=20),
    title=st.text(min_size=1, max_size=20),
    duration_ms=st.integers(min_value=1000, max_value=600000),
)
def test_score_is_int_and_official_audio_not_penalised(artist: str, title: str, duration_ms: int) -> None:
    base = {"channel": artist, "title": title, "duration": duration_ms / 1000.0, "view_count": 100}
    official = dict(base, title=title + " official audio")
    assert isinstance(_ORCH._score_youtube_candidate(base, _track(duration_ms)), int)
    assert _ORCH._score_youtube_candidate(official, _track(duration_ms)) >= _ORCH._score_youtube_candidate(base, _track(duration_ms))


@_settings
@given(
    expected_s=st.integers(min_value=10, max_value=600),
    extra_s=st.integers(min_value=1, max_value=120),
)
def test_score_duration_penalty_monotonic(expected_s: int, extra_s: int) -> None:
    track = _track(expected_s * 1000)
    info_close = {"channel": "a", "title": "t", "duration": expected_s, "view_count": 0}
    info_far = {"channel": "a", "title": "t", "duration": expected_s + extra_s, "view_count": 0}
    assert _ORCH._score_youtube_candidate(info_close, track) >= _ORCH._score_youtube_candidate(info_far, track)
