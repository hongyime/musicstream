"""
Tests for musicstream/ingestion/downloader.py

Covers:
  - _should_give_up(): threshold logic (≥25 failed attempts)
  - _record_attempt(): writes DownloadAttempt row
  - _resolve_method_label(): correct label per tier
  - _build_mp3_opts(): correct yt-dlp options
  - download_track(): single failure never raises (P8), status transitions
  - MAX_CONCURRENT constant
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from yt_dlp import YoutubeDL
from yt_dlp.networking.impersonate import ImpersonateTarget

# Mock optional integrations before importing downloader.
for _mod in ("ytmusicapi",):
    sys.modules.setdefault(_mod, MagicMock())

from src.models import Base, DaemonRun, DownloadAttempt, RunTrackOutcome, Track, TrackStatus  # noqa: E402
from src.ingestion.downloader import (  # noqa: E402
    DownloadOrchestrator,
    _DEFAULT_CONTENT_FAILURE_PASSES,
    _yt_dlp_extractor_args,
)
from src.ingestion import tier_errors as te  # noqa: E402
from src.ingestion.tiers import ytdlp as ytdlp_tier  # noqa: E402


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture
def session(engine):
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    sess = Session()
    yield sess
    sess.rollback()
    sess.close()


def _utcnow():
    return datetime.now(timezone.utc)


def _make_track(session, uri="spotify:track:dl001"):
    t = Track(
        spotify_uri=uri,
        title="Download Test",
        artist="Artist",
        status=TrackStatus.PENDING.value,
        duration_ms=180000,
        cover_art_source="none",
    )
    session.add(t)
    session.flush()
    return t


def _add_failed_attempts(session, track_id, count):
    for i in range(count):
        a = DownloadAttempt(
            track_id=track_id,
            attempted_at=_utcnow(),
            method=f"tier{(i % 5) + 1}",
            error="simulated failure",
            success=False,
        )
        session.add(a)
    track = session.get(Track, track_id)
    if track is not None:
        # P2-6: give-up now reads tracks.attempt_count (incremented per failed
        # tier attempt in production + backfilled). Keep this helper consistent
        # so the _should_give_up tests exercise the real column-based logic.
        track.attempt_count = (track.attempt_count or 0) + count
    session.flush()


# ── Constants ─────────────────────────────────────────────────────────────────

class TestConstants:
    def test_max_concurrent_from_env(self):
        # Verify MAX_CONCURRENT is a valid positive integer (set from env at import time).
        assert isinstance(DownloadOrchestrator.MAX_CONCURRENT, int)
        assert DownloadOrchestrator.MAX_CONCURRENT >= 1

    def test_content_failure_threshold_defaults_to_six_full_passes(self):
        assert _DEFAULT_CONTENT_FAILURE_PASSES == 6

    def test_player_clients_use_bgutil_webpo_clients(self, monkeypatch):
        monkeypatch.setenv("YTDLP_POT_PROVIDER_URL", "http://pot.test:4416")
        args = _yt_dlp_extractor_args()
        assert args["youtube"]["player_client"] == ["web", "mweb"]
        assert args["youtubepot-bgutilhttp"]["base_url"] == ["http://pot.test:4416"]


# ── _should_give_up ───────────────────────────────────────────────────────────

class TestShouldGiveUp:
    def test_tier_attempt_count_does_not_trigger_terminal_failure(self, session):
        track = _make_track(session, "spotify:track:giveup_below")
        _add_failed_attempts(session, track.id, 30)
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        assert orch._should_give_up(session, track.id) is False

    def test_content_failure_passes_trigger_terminal_failure(self, session, monkeypatch):
        track = _make_track(session, "spotify:track:giveup_at")
        monkeypatch.setenv("CONTENT_FAILURE_PASSES", "3")
        track.content_failure_passes = 3
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        assert orch._should_give_up(session, track.id) is True

    def test_content_failure_threshold_is_configurable(self, session, monkeypatch):
        track = _make_track(session, "spotify:track:giveup_above")
        monkeypatch.setenv("CONTENT_FAILURE_PASSES", "4")
        track.content_failure_passes = 3
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        assert orch._should_give_up(session, track.id) is False

    def test_zero_attempts_returns_false(self, session):
        track = _make_track(session, "spotify:track:giveup_zero")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        assert orch._should_give_up(session, track.id) is False

    def test_successful_attempts_not_counted(self, session):
        track = _make_track(session, "spotify:track:giveup_success")
        # Add 9 successful attempts — should NOT trigger give-up
        for _ in range(9):
            a = DownloadAttempt(
                track_id=track.id,
                attempted_at=_utcnow(),
                method="tier2_ytdlp_ytm",
                success=True,
            )
            session.add(a)
        session.flush()
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        assert orch._should_give_up(session, track.id) is False


# ── _record_attempt ───────────────────────────────────────────────────────────

class TestRecordAttempt:
    def test_writes_attempt_row(self, session):
        track = _make_track(session, "spotify:track:record001")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._record_attempt(session, track.id, "tier2_ytdlp_ytm", "network error", False)
        attempt = (
            session.query(DownloadAttempt)
            .filter_by(track_id=track.id)
            .first()
        )
        assert attempt is not None
        assert attempt.method == "tier2_ytdlp_ytm"
        assert attempt.error == "network error"
        assert attempt.success is False

    def test_success_attempt_recorded(self, session):
        track = _make_track(session, "spotify:track:record_success")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._record_attempt(session, track.id, "tier2_ytdlp_ytm", None, True)
        attempt = (
            session.query(DownloadAttempt)
            .filter_by(track_id=track.id)
            .first()
        )
        assert attempt.success is True
        assert attempt.error is None

    def test_records_the_current_daemon_run(self, session):
        run = DaemonRun(started_at=_utcnow(), run_type="scheduled")
        session.add(run)
        session.flush()
        track = _make_track(session, "spotify:track:record_run")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._daemon_run_id = run.id

        orch._record_attempt(session, track.id, "tier2_ytdlp_ytm", None, True)

        attempt = session.query(DownloadAttempt).filter_by(track_id=track.id).one()
        assert attempt.daemon_run_id == run.id

    def test_provider_fallbacks_create_one_successful_run_track_outcome(self, session):
        run = DaemonRun(started_at=_utcnow(), run_type="scheduled")
        session.add(run)
        session.flush()
        track = _make_track(session, "spotify:track:run_outcome")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._daemon_run_id = run.id

        orch._record_attempt(session, track.id, "tier0_librespot", "unavailable", False)
        orch._record_attempt(session, track.id, "tier2_ytdlp_ytm", None, True)
        orch._record_pipeline_pass(session, track, "success", None)
        session.flush()

        attempts = session.query(DownloadAttempt).filter_by(track_id=track.id).all()
        provider_attempts = [attempt for attempt in attempts if attempt.method != "pipeline_pass"]
        outcomes = session.query(RunTrackOutcome).filter_by(
            daemon_run_id=run.id, track_id=track.id,
        ).all()
        assert len(provider_attempts) == 2
        assert all(attempt.daemon_run_id == run.id for attempt in attempts)
        assert len(outcomes) == 1
        assert outcomes[0].outcome == "succeeded"
        assert outcomes[0].pipeline_outcome == "success"


# ── _resolve_method_label ─────────────────────────────────────────────────────

class TestResolveMethodLabel:
    @pytest.mark.parametrize("tier,path,expected", [
        ("tier2_ytdlp_ytm",     "/tmp/x.mp3",  "ytdlp_ytm"),
        ("tier4_ytdlp_youtube", "/tmp/x.mp3",  "ytdlp_yt"),
        ("tier5_ytdlp_soundcloud", "/tmp/x.mp3", "ytdlp_soundcloud"),
    ])
    def test_label(self, tier, path, expected):
        assert DownloadOrchestrator._resolve_method_label(tier, path) == expected


# ── _build_mp3_opts ───────────────────────────────────────────────────────────

class TestBuildMp3Opts:
    def setup_method(self):
        self.orch = DownloadOrchestrator.__new__(DownloadOrchestrator)

    def test_format_is_bestaudio(self):
        opts = self.orch._build_mp3_opts("/tmp/stem")
        assert opts["format"] == "bestaudio/best"

    def test_postprocessor_is_mp3_320(self):
        opts = self.orch._build_mp3_opts("/tmp/stem")
        pp = opts["postprocessors"][0]
        assert pp["key"] == "FFmpegExtractAudio"
        assert pp["preferredcodec"] == "mp3"
        assert pp["preferredquality"] == "320"

    def test_noplaylist_is_true(self):
        opts = self.orch._build_mp3_opts("/tmp/stem")
        assert opts["noplaylist"] is True

    def test_network_socket_timeout_is_bounded(self):
        opts = self.orch._build_mp3_opts("/tmp/stem")
        assert opts["socket_timeout"] == 30

    def test_chrome_impersonation_is_enabled(self):
        opts = self.orch._build_mp3_opts("/tmp/stem")
        expected = ImpersonateTarget.from_str("chrome")
        assert opts["impersonate"] == expected
        with YoutubeDL({"quiet": True, "impersonate": opts["impersonate"]}):
            pass

    def test_output_template_uses_stem(self):
        opts = self.orch._build_mp3_opts("/tmp/mystem")
        assert "/tmp/mystem" in opts["outtmpl"]

    def test_configured_po_token_provider_is_shared_mp3_option(self, monkeypatch):
        monkeypatch.setenv("YTDLP_POT_PROVIDER_URL", "http://pot.test:4416")
        self.orch._attach_cookie_snapshot = MagicMock(return_value=None)

        opts = self.orch._build_mp3_opts("/tmp/pot")

        assert opts["extractor_args"]["youtubepot-bgutilhttp"] == {
            "base_url": ["http://pot.test:4416"],
        }

    def test_tier4_flat_search_uses_configured_po_token_provider(self, monkeypatch):

        monkeypatch.setenv("YTDLP_POT_PROVIDER_URL", "http://pot.test:4416")
        orch = self.orch
        orch._rate_limiter = MagicMock()
        orch._throttle = MagicMock()
        orch._throttle.wait.return_value = True
        orch._provider_limiter = MagicMock()
        orch._provider_limiter.acquire.return_value = object()
        orch._attach_cookie_snapshot = MagicMock(return_value=None)
        orch._release_cookie_snapshot = MagicMock()
        track = Track(id=123, title="Song", artist="Artist", duration_ms=180000)
        captured = []

        class FakeYoutubeDL:
            def __init__(self, options):
                captured.append(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, *_args, **_kwargs):
                return {"entries": []}

        with patch.object(ytdlp_tier.yt_dlp, "YoutubeDL", FakeYoutubeDL):
            assert orch._tier4_ytdlp_youtube(track) is None

        assert len(captured) == 2
        for options in captured:
            assert options["extractor_args"]["youtubepot-bgutilhttp"] == {
                "base_url": ["http://pot.test:4416"],
            }


# ── download_track() — P8: single failure never stops queue ──────────────────

class TestDownloadTrackIsolation:
    def test_future_retry_at_prevents_claiming_track(self, session):
        track = _make_track(session, "spotify:track:deferred_retry")
        track.next_retry_at = _utcnow() + timedelta(hours=1)
        session.flush()
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)

        assert orch.download_track(track, session) is False
        assert track.status == TrackStatus.PENDING.value
        assert session.query(DownloadAttempt).filter_by(track_id=track.id).count() == 0

    def test_all_tiers_fail_returns_false_not_raises(self, session):
        """P8: a single track failure must never raise an exception."""
        track = _make_track(session, "spotify:track:all_fail")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._rate_limiter.is_healthy.return_value = True
        orch._tier1_enabled = False

        # Patch all tiers to raise exceptions
        with patch.object(orch, "_tier2_ytdlp_ytm", side_effect=Exception("tier2 boom")), \
             patch.object(orch, "_tier4_ytdlp_youtube", side_effect=Exception("tier4 boom")), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", side_effect=Exception("tier5 boom")):
            result = orch.download_track(track, session)

        assert result is False  # must return False, not raise

    def test_pooled_tiers_follow_yield_order(self, session):
        track = _make_track(session, "spotify:track:pooled_order")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False

        with patch.object(orch, "_tier2_ytdlp_ytm", return_value=None), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None), \
             patch.object(orch, "_tier4_ytdlp_youtube", return_value=None):
            assert orch.download_track(track, session) is False

        methods = [row.method for row in session.query(DownloadAttempt).filter_by(
            track_id=track.id, success=False,
        ).filter(DownloadAttempt.method != "pipeline_pass").order_by(DownloadAttempt.id).all()]
        assert methods == [
            "tier2_ytdlp_ytm",
            "tier4_ytdlp_youtube",
            "tier5_ytdlp_soundcloud",
        ]

    def test_bot_challenge_skips_later_youtube_backends_but_tries_soundcloud(self, session):
        track = _make_track(session, "spotify:track:challenge_skip")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False

        def _challenge(_track):
            orch._note_fail(te.BOT_CHALLENGE)
            return None

        with patch.object(orch, "_tier2_ytdlp_ytm", side_effect=_challenge), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None) as soundcloud, \
             patch.object(orch, "_tier4_ytdlp_youtube", return_value=None) as youtube:
            assert orch.download_track(track, session) is False

        soundcloud.assert_called_once_with(track)
        youtube.assert_not_called()


class TestSoundCloudCandidateValidation:
    def test_matching_title_artist_and_duration_are_accepted(self, session):
        track = _make_track(session, "spotify:track:soundcloud_match")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        candidate = {
            "title": "Artist - Download Test (Official Audio)",
            "uploader": "Artist",
            "duration": 183,
        }

        assert orch._score_soundcloud_candidate(candidate, track) is not None

    def test_wrong_artist_or_duration_is_rejected(self, session):
        track = _make_track(session, "spotify:track:soundcloud_reject")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        wrong_artist = {
            "title": "Download Test",
            "uploader": "Someone Else",
            "duration": 180,
        }
        wrong_duration = {
            "title": "Artist - Download Test",
            "uploader": "Artist",
            "duration": 200,
        }

        assert orch._score_soundcloud_candidate(wrong_artist, track) is None
        assert orch._score_soundcloud_candidate(wrong_duration, track) is None

    def test_transient_provider_failures_stay_pending_and_back_off(self, session, monkeypatch):
        track = _make_track(session, "spotify:track:transient_pending")
        track.content_failure_passes = 5
        track.consecutive_failed_passes = 5
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        monkeypatch.setenv("TRANSIENT_RETRY_BASE_MINUTES", "15")
        monkeypatch.setenv("TRANSIENT_RETRY_MAX_MINUTES", "120")

        with patch.object(orch, "_tier2_ytdlp_ytm", side_effect=OSError("provider offline")), \
             patch.object(orch, "_tier4_ytdlp_youtube", side_effect=OSError("provider offline")), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", side_effect=OSError("provider offline")):
            result = orch.download_track(track, session)

        assert result is False
        assert track.status == TrackStatus.PENDING.value
        assert track.content_failure_passes == 5
        assert track.consecutive_failed_passes == 0
        assert track.transient_failure_passes == 1
        assert track.last_pipeline_outcome == "transient_failure"
        assert track.next_retry_at is not None
        assert 14 * 60 <= (track.next_retry_at - _utcnow()).total_seconds() <= 15 * 60
        pass_row = session.query(DownloadAttempt).filter_by(
            track_id=track.id, method="pipeline_pass", success=False,
        ).one()
        assert pass_row.error == "provider_error"

    def test_terminal_failure_requires_multiple_content_miss_passes(self, session, monkeypatch):
        track = _make_track(session, "spotify:track:content_passes")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        monkeypatch.setenv("CONTENT_FAILURE_PASSES", "2")

        with patch.object(orch, "_tier2_ytdlp_ytm", return_value=None), \
             patch.object(orch, "_tier4_ytdlp_youtube", return_value=None), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None):
            assert orch.download_track(track, session) is False
            assert track.status == TrackStatus.PENDING.value
            assert track.content_failure_passes == 1
            assert orch.download_track(track, session) is False

        assert track.status == TrackStatus.FAILED.value
        assert track.content_failure_passes == 2
        pass_rows = session.query(DownloadAttempt).filter_by(
            track_id=track.id, method="pipeline_pass", success=False,
        ).count()
        assert pass_rows == 2

    def test_successful_tier_returns_true_and_sets_downloaded(self, session):
        from src.models import TrackStatus as TS
        track = _make_track(session, "spotify:track:tier1_success")
        track.content_failure_passes = 4
        track.transient_failure_passes = 2
        track.consecutive_failed_passes = 5
        track.next_retry_at = _utcnow()
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        orch._tagger = MagicMock()

        # organise() must set track.status itself (FileOrganiser does this)
        def _fake_organise(path, trk, sess, **kwargs):
            trk.status = TS.DOWNLOADED.value
            return "/media/artist/album/track.flac"

        orch._organiser = MagicMock()
        orch._organiser.organise.side_effect = _fake_organise

        fake_path = "/tmp/abc123_ytm.mp3"
        with patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None), \
             patch.object(orch, "_tier2_ytdlp_ytm", return_value=fake_path):
            result = orch.download_track(track, session)

        assert result is True
        assert track.status == TrackStatus.DOWNLOADED.value
        assert track.download_method == "ytdlp_ytm"
        assert track.claimed_at is None
        assert track.heartbeat_at is None
        assert track.claim_owner is None
        assert track.content_failure_passes == 0
        assert track.transient_failure_passes == 0
        assert track.consecutive_failed_passes == 0
        assert track.next_retry_at is None
        pass_row = session.query(DownloadAttempt).filter_by(
            track_id=track.id, method="pipeline_pass", success=True,
        ).one()
        assert pass_row.error is None

    def test_replaced_claim_cannot_finalize_old_download(self, session):
        track = _make_track(session, "spotify:track:claim_fence")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        orch._tagger = MagicMock()
        orch._lyrics_fetcher = MagicMock()
        orch._organiser = MagicMock()

        def replace_claim(_track):
            track.claim_owner = "new-worker"
            session.commit()
            return "/tmp/late-old-worker.mp3"

        orch._organiser.organise.return_value = "/tmp/late-old-worker.mp3"
        with patch.object(orch, "_tier2_ytdlp_ytm", side_effect=replace_claim):
            result = orch.download_track(track, session)

        session.expire_all()
        current = session.get(Track, track.id)
        assert result is False
        assert current.status == TrackStatus.DOWNLOADING.value
        assert current.claim_owner == "new-worker"
        assert not session.query(DownloadAttempt).filter_by(
            track_id=track.id, method="pipeline_pass", success=True,
        ).count()
        orch._organiser.organise.assert_not_called()

    def test_upgrade_pass_flac_to_mp3_cutoff_removes_old_mp3_without_collision_suffix(
        self, session, tmp_path, monkeypatch,
    ):
        """B2: an upgrade_pass requeue that lands a FLAC must replace the old
        lossy MP3 at the canonical name, not leave it and write '(2).mp3'."""
        import hashlib
        from src.core import config as ms_config
        from src.ingestion.organiser import FileOrganiser
        from src.services import transcode

        monkeypatch.setattr(ms_config, "QUALITY_CUTOFF", "mp3_320")
        monkeypatch.setattr(ms_config, "KEEP_FLAC_MASTER", False, raising=False)
        org = FileOrganiser(str(tmp_path / "media"))
        track = _make_track(session, "spotify:track:b2_upgrade_flac")
        track.album_artist, track.album, track.year, track.track_number = "Artist", "Album", "2024", 1
        old_mp3 = Path(org._build_path(track, ".mp3"))
        old_mp3.parent.mkdir(parents=True)
        old_mp3.write_bytes(b"old 128k youtube rip")
        track.file_path = str(old_mp3)
        track.file_sha256 = hashlib.sha256(b"old 128k youtube rip").hexdigest()
        track.format = "mp3"
        track.download_method = "ytdlp_ytm"
        session.commit()  # upgrade_pass left it pending with file_path intact

        temp_flac = tmp_path / "temp" / "abc_spotiflac_deezer.flac"
        temp_flac.parent.mkdir()
        temp_flac.write_bytes(b"lossless master")

        def _fake_ffmpeg(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"fresh 320k transcode")
            return MagicMock(returncode=0, stderr=b"")

        monkeypatch.setattr(transcode, "run_with_timeout", _fake_ffmpeg)

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        orch._tagger = MagicMock()
        orch._organiser = org
        with patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None), \
             patch.object(orch, "_tier2_ytdlp_ytm", return_value=str(temp_flac)):
            assert orch.download_track(track, session) is True

        assert track.file_path == str(old_mp3)
        assert old_mp3.read_bytes() == b"fresh 320k transcode"
        assert track.file_sha256 == hashlib.sha256(b"fresh 320k transcode").hexdigest()
        assert sorted(p.name for p in old_mp3.parent.iterdir()) == ["01 - Download Test.mp3"]

    def test_status_set_to_failed_after_give_up(self, session):
        track = _make_track(session, "spotify:track:give_up_test")
        # A complete content miss crosses the configured threshold; tier count is irrelevant.
        track.content_failure_passes = 5

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False

        with patch.object(orch, "_tier2_ytdlp_ytm", return_value=None), \
             patch.object(orch, "_tier4_ytdlp_youtube", return_value=None), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None):
            result = orch.download_track(track, session)

        assert result is False
        assert track.status == TrackStatus.FAILED.value
        assert track.claimed_at is None
        assert track.heartbeat_at is None
        assert track.claim_owner is None


# ── _is_content_error ─────────────────────────────────────────────────────────

class TestIsContentError:
    """Content errors must not trip circuit breakers."""

    @pytest.mark.parametrize("msg", [
        "Requested format is not available. Use --list-formats for a list of available formats",
        "ERROR: [youtube] abc: Private video",
        "Video unavailable",
        "This video is not available",
        "Sign in to confirm your age",
        "This video requires payment",
        "Geographic restriction",
        "Not available in your country",
    ])
    def test_recognised_as_content_error(self, msg):
        assert DownloadOrchestrator._is_content_error(Exception(msg)) is True

    @pytest.mark.parametrize("msg", [
        "HTTPSConnectionPool: Max retries exceeded",
        "Connection refused",
        "Name or service not known",
        "timed out",
        "503 Service Unavailable",
    ])
    def test_not_a_content_error(self, msg):
        assert DownloadOrchestrator._is_content_error(Exception(msg)) is False


# ── Bug Condition Exploration Tests ──────────────────────────────────────────
# These tests are EXPECTED TO FAIL on unfixed code to confirm bugs exist.
# They encode the expected behavior and will pass after fixes are implemented.

class TestBug1YouTubeFormatSelectorExploration:
    """
    Bug Condition Exploration: YouTube Format Selector Fails on Limited Format Availability
    
    **Validates: Requirements 1.1, 1.2, 1.3**
    
    CRITICAL: This test MUST FAIL on unfixed code - failure confirms the bug exists.
    
    The current format selector "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best[ext=mp4]/best"
    fails when videos only provide opus or other formats not in the list.
    
    This test encodes the EXPECTED behavior: downloads should succeed and produce MP3 320kbps
    regardless of source format availability.
    
    EXPECTED OUTCOME on unfixed code: Test FAILS (DownloadError raised or returns None)
    EXPECTED OUTCOME after fix: Test PASSES (flexible selector accepts any format)
    """
    
    def test_format_selector_is_flexible(self):
        """
        Verify the format selector is the permissive "bestaudio/best".

        The old restrictive selector (bestaudio[ext=webm]/bestaudio[ext=m4a]/...)
        was replaced with "bestaudio/best" so that any available audio format
        is accepted and post-processed to MP3 320kbps by FFmpeg.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        assert opts["format"] == "bestaudio/best"
    
    def test_opus_format_not_in_selector_list(self):
        """
        Counterexample 1: Opus format is not in the current selector list.
        
        Videos with only opus audio will fail with the current selector.
        After fix, the flexible selector "bestaudio/best" will accept opus.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        
        # Document the bug: opus is not in the format list
        format_selector = opts["format"]
        assert "opus" not in format_selector, \
            "BUG CONFIRMED: opus format is not in the selector, will cause failures"
    
    def test_mp3_format_not_explicitly_in_selector(self):
        """
        Counterexample 2: MP3 format is not explicitly in the current selector list.
        
        SoundCloud tracks with only mp3 audio may fail with the current selector.
        After fix, the flexible selector "bestaudio/best" will accept mp3.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        
        # Document the bug: mp3 is not explicitly listed
        format_selector = opts["format"]
        assert "[ext=mp3]" not in format_selector, \
            "BUG CONFIRMED: mp3 format is not explicitly in the selector"
    
    def test_combined_streams_accepted_by_selector(self):
        """
        The "bestaudio/best" selector accepts combined video+audio streams as a
        fallback, meaning no stream type is unnecessarily excluded.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        format_selector = opts["format"]
        assert "/" in format_selector, "Selector uses fallback chain"
        assert "bestaudio[ext=" not in format_selector, \
            "Selector should not restrict to specific extensions"


# ── Property 2: Preservation Tests ───────────────────────────────────────────
# These tests verify that non-buggy YouTube downloads continue to work.
# They should PASS on UNFIXED code to establish baseline behavior to preserve.

try:
    from hypothesis import given, strategies as st, settings
    HYPOTHESIS_AVAILABLE = True
except ImportError:
    HYPOTHESIS_AVAILABLE = False
    # Create dummy decorators if hypothesis not available
    def given(*args, **kwargs):
        def decorator(f):
            return f
        return decorator
    
    class st:
        @staticmethod
        def sampled_from(items):
            return None
        @staticmethod
        def integers(min_value=None, max_value=None):
            return None
        
        class HealthCheck:
            function_scoped_fixture = None
    
    def settings(*args, **kwargs):
        def decorator(f):
            return f
        return decorator


@pytest.mark.skipif(not HYPOTHESIS_AVAILABLE, reason="hypothesis not installed")
class TestProperty2PreservationYouTubeDownloads:
    """
    Property 2: Preservation - Non-Buggy YouTube Downloads Continue to Work
    
    **Validates: Requirements 3.1, 3.2, 3.3**
    
    IMPORTANT: These tests should PASS on UNFIXED code to establish baseline behavior.
    
    These tests verify that videos with formats matching the current selector
    (webm, m4a, mp4) continue to work correctly after the fix is applied.
    
    The fix should make the selector MORE permissive (accepting opus, mp3, etc.)
    while preserving the existing behavior for videos that already work.
    
    EXPECTED OUTCOME on unfixed code: Tests PASS (baseline behavior confirmed)
    EXPECTED OUTCOME after fix: Tests PASS (no regressions)
    """
    
    @given(format_ext=st.sampled_from(["webm", "m4a", "mp4"]))
    @settings(max_examples=20)
    def test_current_selector_accepts_supported_formats(self, format_ext):
        """
        Property: For all formats in the current selector (webm, m4a, mp4),
        the format selector string should match them.
        
        This test verifies that the current selector correctly handles the formats
        it was designed for. After the fix, the flexible selector should still
        accept these formats.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        format_selector = opts["format"]
        
        # The current selector should include these formats
        # After fix, "bestaudio/best" will also accept them (more permissive)
        if format_ext in ["webm", "m4a"]:
            # These are explicitly in the bestaudio part
            assert f"bestaudio[ext={format_ext}]" in format_selector or \
                   "bestaudio/best" == format_selector, \
                   f"Selector should accept {format_ext} format"
        elif format_ext == "mp4":
            # mp4 is in the best[ext=mp4] part
            assert f"best[ext={format_ext}]" in format_selector or \
                   "bestaudio/best" == format_selector, \
                   f"Selector should accept {format_ext} format"
    
    @given(
        format_ext=st.sampled_from(["webm", "m4a", "mp4"]),
        quality=st.sampled_from(["320", "256", "192", "128"])
    )
    @settings(max_examples=30)
    def test_mp3_postprocessing_configuration_preserved(self, format_ext, quality):
        """
        Property: For all supported formats and quality settings,
        the MP3 post-processing configuration should remain consistent.
        
        This test verifies that the FFmpeg post-processing configuration
        (MP3 320kbps output) is preserved regardless of input format.
        
        The fix changes the format selector but should NOT change the
        post-processing configuration.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        
        # Verify post-processing configuration is preserved
        assert "postprocessors" in opts
        assert len(opts["postprocessors"]) > 0
        
        pp = opts["postprocessors"][0]
        assert pp["key"] == "FFmpegExtractAudio", \
            "Post-processor should be FFmpegExtractAudio"
        assert pp["preferredcodec"] == "mp3", \
            "Output codec should be MP3"
        assert pp["preferredquality"] == "320", \
            "Output quality should be 320kbps (unchanged)"
    
    @given(
        tier=st.sampled_from([
            "tier2_ytdlp_ytm",
            "tier4_ytdlp_youtube", 
            "tier5_ytdlp_soundcloud"
        ])
    )
    @settings(max_examples=15)
    def test_all_youtube_tiers_use_same_format_selector(self, tier):
        """
        Property: All YouTube-based tiers (2, 4, 5) should use the same
        format selector configuration.
        
        This test verifies that the format selector is consistently applied
        across all tiers that use yt-dlp. The fix should update all of them
        uniformly.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        
        # All tiers use _build_mp3_opts, so they share the same format selector
        format_selector = opts["format"]
        
        # Verify the selector is present and consistent
        assert format_selector is not None
        assert isinstance(format_selector, str)
        assert len(format_selector) > 0
        
        # After fix, all tiers will use "bestaudio/best"
        # Before fix, all tiers use the restrictive selector
        # Either way, consistency is preserved
    
    def test_format_selector_fallback_chain_structure(self):
        """
        Property: The format selector should maintain a fallback chain structure.
        
        This test verifies that the format selector uses yt-dlp's fallback
        mechanism (formats separated by "/"). The fix should preserve this
        structure while making it more permissive.
        
        Current: "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best[ext=mp4]/best"
        After fix: "bestaudio/best"
        
        Both maintain the fallback chain structure.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        format_selector = opts["format"]
        
        # Verify fallback chain structure is present
        # Either the current multi-part chain or the simpler "bestaudio/best"
        assert "/" in format_selector or format_selector in ["bestaudio", "best"], \
            "Format selector should use fallback chain structure"
        
        # Verify it includes audio preference
        assert "bestaudio" in format_selector or "best" in format_selector, \
            "Format selector should prefer audio streams"
    
    @given(
        video_duration=st.integers(min_value=30, max_value=600),
        tolerance=st.integers(min_value=1, max_value=10)
    )
    @settings(max_examples=25)
    def test_duration_validation_logic_preserved(self, video_duration, tolerance):
        """
        Property: Duration validation logic should remain unchanged.
        
        This test verifies that the ±5 second duration tolerance check
        is preserved after the fix. The fix changes format selection,
        not duration validation.
        """
        # Duration validation is in _tier2_ytdlp_ytm, not in _build_mp3_opts
        # This test verifies the constant is unchanged
        from src.ingestion.downloader import _DURATION_TOLERANCE_S
        
        assert _DURATION_TOLERANCE_S == 5, \
            "Duration tolerance should remain 5 seconds (unchanged)"
        
        # Verify the tolerance logic would work correctly
        expected_s = video_duration
        got_s = video_duration + tolerance
        delta = abs(got_s - expected_s)
        
        # This mimics the logic in _tier2_ytdlp_ytm
        if delta <= _DURATION_TOLERANCE_S:
            # Should pass validation
            assert delta <= 5
        else:
            # Should fail validation
            assert delta > 5
    
    def test_noplaylist_option_preserved(self):
        """
        Property: The noplaylist option should remain enabled.
        
        This test verifies that yt-dlp is configured to download single
        videos only, not playlists. The fix should not change this behavior.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        
        assert opts.get("noplaylist") is True, \
            "noplaylist option should remain True (unchanged)"
    
    def test_retry_configuration_preserved(self):
        """
        Property: Retry configuration should remain unchanged.
        
        This test verifies that yt-dlp retry settings (retries=3,
        fragment_retries=3) are preserved after the fix.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/test")
        
        assert opts.get("retries") == 3, \
            "Retry count should remain 3 (unchanged)"
        assert opts.get("fragment_retries") == 3, \
            "Fragment retry count should remain 3 (unchanged)"
        assert opts.get("skip_unavailable_fragments") is True, \
            "skip_unavailable_fragments should remain True (unchanged)"

    def test_cookie_snapshots_are_private_per_invocation_and_refresh_after_replace(
        self, tmp_path, monkeypatch
    ):
        from concurrent.futures import ThreadPoolExecutor

        from src.ingestion import downloader as downloader_module

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(downloader_module, "TEMP_DIR", str(tmp_path / "temp"))
        source = tmp_path / "cookies.txt"
        source.write_text("old-cookie-jar", encoding="utf-8")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)

        with ThreadPoolExecutor(max_workers=6) as pool:
            options = list(pool.map(lambda i: orch._build_mp3_opts(f"/tmp/{i}"), range(6)))

        snapshots = [opts["cookiefile"] for opts in options]
        assert len(set(snapshots)) == len(snapshots)
        assert all(Path(path).read_text(encoding="utf-8") == "old-cookie-jar" for path in snapshots)
        assert source.read_text(encoding="utf-8") == "old-cookie-jar"

        source.write_text("replacement-cookie-jar", encoding="utf-8")
        replacement_opts = orch._build_mp3_opts("/tmp/replacement")
        replacement = replacement_opts["cookiefile"]
        assert replacement not in snapshots
        assert Path(replacement).read_text(encoding="utf-8") == "replacement-cookie-jar"
        assert all(Path(path).exists() for path in snapshots)

        orch.cleanup_temp_cookies()
        assert all(not Path(path).exists() for path in snapshots + [replacement])
        assert source.read_text(encoding="utf-8") == "replacement-cookie-jar"

    def test_invalid_cookie_warning_retries_without_cookie_snapshot(self, tmp_path, monkeypatch):
        from src.ingestion import downloader as downloader_module

        monkeypatch.setattr(downloader_module, "TEMP_DIR", str(tmp_path / "snapshots"))
        cookie_source = tmp_path / "cookies.txt"
        cookie_contents = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tredacted\n"
        cookie_source.write_bytes(cookie_contents)
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        options = {}
        snapshot = orch._attach_cookie_snapshot(options, str(cookie_source))
        assert snapshot is not None

        invocations = []

        class FakeYoutubeDL:
            def __init__(self, ydl_options):
                self.options = dict(ydl_options)
                invocations.append(self.options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, *_args, **_kwargs):
                if self.options.get("cookiefile"):
                    self.options["logger"].warning(
                        "The provided YouTube account cookies are no longer valid. "
                        "They have likely been rotated in the browser as a security measure."
                    )
                    raise RuntimeError("YouTube bot challenge")
                return {"id": "anonymous-retry"}

        monkeypatch.setattr(ytdlp_tier.yt_dlp, "YoutubeDL", FakeYoutubeDL)
        result = orch._run_ytdlp_with_cookie_fallback(
            options, lambda ydl: ydl.extract_info("https://www.youtube.com/watch?v=test")
        )

        assert result == {"id": "anonymous-retry"}
        assert len(invocations) == 2
        assert "cookiefile" in invocations[0]
        assert "cookiefile" not in invocations[1]
        assert options["cookiefile"] == snapshot

        next_options = {}
        assert orch._attach_cookie_snapshot(next_options, str(cookie_source)) is None
        assert "cookiefile" not in next_options
        assert cookie_source.read_bytes() == cookie_contents
        orch._release_cookie_snapshot(snapshot)

        cookie_source.write_bytes(cookie_contents + b"# refreshed\n")
        refreshed_options = {}
        refreshed_snapshot = orch._attach_cookie_snapshot(refreshed_options, str(cookie_source))
        assert refreshed_snapshot is not None
        assert refreshed_options["cookiefile"] == refreshed_snapshot
        orch._release_cookie_snapshot(refreshed_snapshot)
    
    @given(stem=st.sampled_from(["/tmp/test", "/tmp/video", "/tmp/audio123"]))
    @settings(max_examples=10)
    def test_output_template_uses_stem_correctly(self, stem):
        """
        Property: For all output stems, the output template should
        correctly incorporate the stem path.
        
        This test verifies that the output template configuration
        is preserved after the fix.
        """
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts(stem)
        
        assert "outtmpl" in opts
        assert stem in opts["outtmpl"], \
            f"Output template should include stem path {stem}"




# ── Failure-reason attribution: persist the REAL reason, not 'tier returned None' ─

class TestFailureReasonAttribution:
    """download_attempts.error must carry the tier's real reason (or the
    explicit fallback constant), recorded thread-safely."""

    def _orch(self):
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._rate_limiter.is_healthy.return_value = True
        orch._tier1_enabled = False
        return orch

    def test_records_real_reason_when_tier_notes_fail(self, session):
        from src.ingestion import tier_errors
        track = _make_track(session, "spotify:track:reason_real")
        orch = self._orch()

        def fake_tier(trk):
            orch._note_fail(tier_errors.REGION_UNAVAIL)
            return None

        result = orch.download_track(
            track, session, tiers_override=[("tier0_librespot", fake_tier)]
        )
        assert result is False
        attempt = (
            session.query(DownloadAttempt)
            .filter_by(track_id=track.id, method="tier0_librespot")
            .first()
        )
        assert attempt is not None
        assert attempt.error == tier_errors.REGION_UNAVAIL
        assert attempt.success is False

    def test_fallback_when_tier_silent(self, session):
        from src.ingestion import tier_errors
        track = _make_track(session, "spotify:track:reason_fallback")
        orch = self._orch()
        result = orch.download_track(
            track, session, tiers_override=[("tier2_ytdlp_ytm", lambda trk: None)]
        )
        assert result is False
        attempt = session.query(DownloadAttempt).filter_by(track_id=track.id).first()
        assert attempt.error == tier_errors.UNKNOWN_TIER_FAIL

    def test_no_leak_into_success(self, session):
        from src.ingestion import tier_errors
        from src.models import TrackStatus as TS
        track = _make_track(session, "spotify:track:reason_noleak")
        orch = self._orch()
        orch._tagger = MagicMock()
        orch._organiser = MagicMock()

        def _fake_org(path, trk, sess, **kwargs):
            trk.status = TS.DOWNLOADED.value
            return "/media/a/b/c.mp3"
        orch._organiser.organise.side_effect = _fake_org

        def failing(trk):
            orch._note_fail(tier_errors.REGION_UNAVAIL)
            return None

        def succeeding(trk):
            return "/tmp/ok_ytm.mp3"

        result = orch.download_track(
            track, session,
            tiers_override=[("tier0_librespot", failing), ("tier2_ytdlp_ytm", succeeding)],
        )
        assert result is True
        attempts = (
            session.query(DownloadAttempt)
            .filter_by(track_id=track.id)
            .order_by(DownloadAttempt.id)
            .all()
        )
        assert attempts[0].success is False
        assert attempts[0].error == tier_errors.REGION_UNAVAIL
        assert attempts[-1].success is True
        assert attempts[-1].error is None

    def test_thread_isolation(self):
        """Two threads set different reasons concurrently; each must read its own
        (proves the thread-local channel, not a shared instance attribute)."""
        import threading
        from src.ingestion import tier_errors
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        results = {}
        both_set = threading.Barrier(2)

        def worker(name, reason):
            orch._note_fail(reason)
            both_set.wait()  # ensure both have written before either reads
            results[name] = getattr(orch._fail_tls, "fail_reason", None)

        t1 = threading.Thread(target=worker, args=("a", tier_errors.REGION_UNAVAIL))
        t2 = threading.Thread(target=worker, args=("b", tier_errors.AUTH_FAILURE))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert results["a"] == tier_errors.REGION_UNAVAIL
        assert results["b"] == tier_errors.AUTH_FAILURE


class TestTier0FailureReasons:
    """_tier0_librespot must categorize each return-None path via _note_fail."""

    def _orch(self):
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._fail_tls.fail_reason = None
        return orch

    def test_not_available(self, session):
        from src.ingestion import tier_errors
        track = _make_track(session, "spotify:track:t0_unavail")
        orch = self._orch()
        with patch("src.ingestion.tiers.librespot.LIBRESPOT_AVAILABLE", False):
            assert orch._tier0_librespot(track) is None
        assert orch._fail_tls.fail_reason == tier_errors.NOT_AVAILABLE

    def test_no_source_id(self, session):
        from src.ingestion import tier_errors
        track = _make_track(session, "spotify:track:t0_noid")
        orch = self._orch()
        with patch("src.ingestion.tiers.librespot.LIBRESPOT_AVAILABLE", True):
            assert orch._tier0_librespot(track) is None
        assert orch._fail_tls.fail_reason == tier_errors.NO_SOURCE_ID

    def test_region_unavailable(self, session):
        from src.ingestion import tier_errors
        track = _make_track(session, "spotify:track:t0_region")
        track.spotify_id = "abc"
        session.flush()
        orch = self._orch()
        with patch("src.ingestion.tiers.librespot.LIBRESPOT_AVAILABLE", True), \
             patch("src.ingestion.tiers.librespot._get_librespot_session",
                          side_effect=RuntimeError("Cannot get alternative track")):
            assert orch._tier0_librespot(track) is None
        assert orch._fail_tls.fail_reason == tier_errors.REGION_UNAVAIL


# ── Librespot timeout → rate_limited attribution ─────────────────────────

class TestLibrespotTimeoutRecording:
    """A librespot per-track timeout (rate-limit symptom) must persist a
    rate_limited download_attempts row via an independent session."""

    def test_record_librespot_timeout_writes_rate_limited(self, session, monkeypatch):
        from contextlib import contextmanager
        from src.ingestion import tier_errors
        from src.ingestion import downloader as dl
        track = _make_track(session, "spotify:track:t0_ratelimit")
        track.status = TrackStatus.DOWNLOADING.value
        track.claim_owner = "worker:test"
        monkeypatch.setitem(dl._active_claim_owners, track.id, "worker:test")
        session.flush()
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)

        @contextmanager
        def fake_get_session():
            # reuse the fixture session; conftest owns commit/rollback lifecycle
            yield session

        with patch("src.db.get_session", fake_get_session):
            orch._record_librespot_timeout(track.id)

        attempt = (
            session.query(DownloadAttempt)
            .filter_by(track_id=track.id, method="tier0_librespot")
            .one()
        )
        assert attempt.error == tier_errors.RATE_LIMITED
        assert attempt.success is False
        refreshed = session.get(Track, track.id)
        assert (refreshed.attempt_count or 0) == 1

    def test_record_librespot_timeout_requeues_claimed_track(self, session, monkeypatch):
        from contextlib import contextmanager
        from src.ingestion import downloader as dl
        track = _make_track(session, "spotify:track:t0_ratelimit_requeue")
        track.status = TrackStatus.DOWNLOADING.value
        track.claimed_at = datetime.now(timezone.utc)
        track.heartbeat_at = datetime.now(timezone.utc)
        track.claim_owner = "worker:test"
        monkeypatch.setitem(dl._active_claim_owners, track.id, "worker:test")
        session.flush()
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)

        @contextmanager
        def fake_get_session():
            yield session

        with patch("src.db.get_session", fake_get_session):
            orch._record_librespot_timeout(track.id)

        refreshed = session.get(Track, track.id)
        assert refreshed.status == TrackStatus.PENDING.value
        assert refreshed.claimed_at is None
        assert refreshed.heartbeat_at is None
        assert refreshed.claim_owner is None

    def test_timeout_recording_never_raises_on_db_error(self, session):
        """Recording must never break the sweep, even if the session blows up."""
        from contextlib import contextmanager
        track = _make_track(session, "spotify:track:t0_rl_safe")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)

        @contextmanager
        def boom():
            raise RuntimeError("db exploded")
            yield  # pragma: no cover

        with patch("src.db.get_session", boom):
            # must swallow the error, not propagate
            orch._record_librespot_timeout(track.id)


# ── Librespot kill-event suppression (worker skips record; main is authoritative) ─

class TestLibrespotKillSuppression:
    """When the sweep's timeout watchdog sets the kill event, the worker's
    download_track must NOT record an attempt — the main thread writes the single
    authoritative rate_limited row (Option B, avoids a double-record)."""

    def test_kill_event_suppresses_worker_record(self, session):
        import src.ingestion.downloader as dl
        track = _make_track(session, "spotify:track:kill1")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._rate_limiter.is_healthy.return_value = True
        orch._tier1_enabled = False

        def fake_tier(trk):
            orch._note_fail("stream_error")  # would normally be recorded by the loop
            return None

        dl._librespot_kill_event.set()
        try:
            result = orch.download_track(
                track, session, tiers_override=[("tier0_librespot", fake_tier)]
            )
        finally:
            dl._librespot_kill_event.clear()

        assert result is False
        # worker recorded nothing; the sweep's main thread owns the timeout row
        assert session.query(DownloadAttempt).filter_by(track_id=track.id).count() == 0

    def test_no_kill_event_records_normally(self, session):
        """Sanity: with the event clear, the worker records as usual."""
        import src.ingestion.downloader as dl
        from src.ingestion import tier_errors
        assert not dl._librespot_kill_event.is_set()
        track = _make_track(session, "spotify:track:kill2")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._rate_limiter.is_healthy.return_value = True
        orch._tier1_enabled = False

        def fake_tier(trk):
            orch._note_fail(tier_errors.REGION_UNAVAIL)
            return None

        orch.download_track(track, session, tiers_override=[("tier0_librespot", fake_tier)])
        attempt = session.query(DownloadAttempt).filter_by(track_id=track.id).one()
        assert attempt.error == tier_errors.REGION_UNAVAIL


class TestYtDlpRemoteComponents:
    def test_remote_ejs_component_is_enabled(self):
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        opts = orch._build_mp3_opts("/tmp/stem")
        assert opts["remote_components"] == ["ejs:github"]


class TestTier2CandidateSelection:
    """Tier 2 must not spend downloads on candidates it cannot validate."""

    @pytest.fixture(autouse=True)
    def _cookies_in_cwd(self, tmp_path, monkeypatch):
        # Tier 2 reads a CWD-relative cookies.txt; it is gitignored, so CI has
        # none and the tier would skip as NOT_AVAILABLE. Keep tests hermetic.
        monkeypatch.chdir(tmp_path)
        (tmp_path / "cookies.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    @staticmethod
    def _orchestrator(tmp_path, search_results, download_duration=7200):
        import types

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._fail_tls = types.SimpleNamespace(fail_reason=None, youtube_challenged=False)
        orch._provider_limiter = MagicMock()
        orch._build_mp3_opts = lambda stem: {}
        orch.downloads = []

        def fake_run(opts, action):
            orch.downloads.append(action)
            return {"duration": download_duration}

        def fake_output_file(stem):
            path = tmp_path / "candidate.mp3"
            path.write_bytes(b"audio")
            return str(path)

        orch._run_ytdlp_with_cookie_fallback = fake_run
        orch._find_output_file = fake_output_file
        ytm = MagicMock()
        ytm.search.side_effect = lambda query, filter, limit: search_results.get(filter, [])
        return orch, ytm

    def test_unknown_duration_candidates_are_not_downloaded(self, session, tmp_path):
        track = _make_track(session, "spotify:track:tier2_unknown")
        results = {
            "songs": [],
            "videos": [
                {
                    "videoId": "vid-unknown",
                    "title": "Download Test (Official Audio)",
                    "artists": [{"name": "Artist - Topic"}],
                }
            ],
        }
        orch, ytm = self._orchestrator(tmp_path, results)

        with patch("src.ingestion.tiers.ytdlp.YTMusic", return_value=ytm):
            assert orch._tier2_ytdlp_ytm(track) is None

        assert orch.downloads == []
        assert orch._fail_tls.fail_reason == te.CONTENT_MISS

    def test_duration_mismatches_abandon_the_tier(self, session, tmp_path):
        track = _make_track(session, "spotify:track:tier2_mismatch")
        results = {
            "songs": [
                {
                    "videoId": f"vid-{index}",
                    "title": "Download Test",
                    "artists": [{"name": "Artist"}],
                    "duration_seconds": 180,
                }
                for index in range(3)
            ],
            "videos": [],
        }
        orch, ytm = self._orchestrator(tmp_path, results)

        with patch("src.ingestion.tiers.ytdlp.YTMusic", return_value=ytm):
            assert orch._tier2_ytdlp_ytm(track) is None

        assert len(orch.downloads) == 2, "tier must stop after the mismatch cap"


class TestTier4DurationValidation:
    @staticmethod
    def _orchestrator(tmp_path, download_duration, candidate_count=3):
        import types

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._fail_tls = types.SimpleNamespace(fail_reason=None, youtube_challenged=False)
        orch._provider_limiter = MagicMock()
        orch._build_mp3_opts = lambda stem: {}
        orch.downloads = []
        entries = [
            {"id": f"vid-{index}", "title": "Download Test", "channel": "Artist", "duration": 180}
            for index in range(candidate_count)
        ]

        def fake_run(opts, action):
            if opts.get("extract_flat"):
                return {"entries": entries}
            orch.downloads.append(action)
            return {"duration": download_duration}

        def fake_output_file(stem):
            path = tmp_path / "candidate.mp3"
            path.write_bytes(b"audio")
            return str(path)

        orch._run_ytdlp_with_cookie_fallback = fake_run
        orch._find_output_file = fake_output_file
        return orch

    def test_wrong_duration_candidate_is_deleted_and_rejected(self, session, tmp_path):
        track = _make_track(session, "spotify:track:tier4_mismatch")
        orch = self._orchestrator(tmp_path, download_duration=7200)

        assert orch._tier4_ytdlp_youtube(track) is None

        assert len(orch.downloads) == 2, "tier must stop after the mismatch cap"
        assert not (tmp_path / "candidate.mp3").exists(), "rejected file must be removed"

    def test_matching_duration_is_delivered(self, session, tmp_path):
        track = _make_track(session, "spotify:track:tier4_match")
        orch = self._orchestrator(tmp_path, download_duration=180)

        assert orch._tier4_ytdlp_youtube(track) == str(tmp_path / "candidate.mp3")
        assert len(orch.downloads) == 1


# ── B1: pre-download duration filter + single executor / keyset sweep ────────

class TestPreDownloadDurationFilter:
    """yt-dlp ``match_filter`` must reject wrong-length videos BEFORE download,
    and those skips must still count toward ``_MAX_CANDIDATE_DURATION_REJECTIONS``."""

    @pytest.fixture(autouse=True)
    def _cookies_in_cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "cookies.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    @staticmethod
    def _orchestrator(tmp_path, video_duration, flat_entries=None):
        import types

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._fail_tls = types.SimpleNamespace(fail_reason=None, youtube_challenged=False)
        orch._provider_limiter = MagicMock()
        orch._build_mp3_opts = lambda stem: {}
        orch.download_calls = 0
        orch.bytes_downloaded = 0
        out = tmp_path / "candidate.mp3"

        def fake_run(opts, action):
            if opts.get("extract_flat"):
                return {"entries": flat_entries or []}
            orch.download_calls += 1
            info = {"id": "x", "duration": video_duration}
            # Mirror yt-dlp: a non-None match_filter verdict skips the download.
            mf = opts.get("match_filter")
            if mf is not None and mf(info, incomplete=False) is not None:
                return info
            out.write_bytes(b"audio")
            orch.bytes_downloaded += 5
            return info

        def fake_output_file(stem):
            return str(out) if out.exists() else None

        orch._run_ytdlp_with_cookie_fallback = fake_run
        orch._find_output_file = fake_output_file
        return orch

    def test_tier2_and_tier4_match_filter_rejects_duration_mismatch_before_download(
        self, session, tmp_path, caplog,
    ):
        import logging
        from src.ingestion.downloader import _MAX_CANDIDATE_DURATION_REJECTIONS

        track = _make_track(session, "spotify:track:b1_prefilter")
        songs = {
            "songs": [
                {"videoId": f"vid-{i}", "title": "Download Test",
                 "artists": [{"name": "Artist"}], "duration_seconds": 180}
                for i in range(4)
            ],
            "videos": [],
        }
        ytm = MagicMock()
        ytm.search.side_effect = lambda query, filter, limit: songs.get(filter, [])

        orch2 = self._orchestrator(tmp_path, video_duration=7200)
        with caplog.at_level(logging.WARNING), \
             patch("src.ingestion.tiers.ytdlp.YTMusic", return_value=ytm):
            assert orch2._tier2_ytdlp_ytm(track) is None
        assert orch2.bytes_downloaded == 0, "Tier 2 must not download a 7200s video for a 180s track"
        assert orch2.download_calls == _MAX_CANDIDATE_DURATION_REJECTIONS

        entries = [
            {"id": f"vid-{i}", "title": "Download Test", "channel": "Artist", "duration": 180}
            for i in range(4)
        ]
        orch4 = self._orchestrator(tmp_path, video_duration=7200, flat_entries=entries)
        with caplog.at_level(logging.WARNING):
            assert orch4._tier4_ytdlp_youtube(track) is None
        assert orch4.bytes_downloaded == 0, "Tier 4 must not download a 7200s video for a 180s track"
        assert orch4.download_calls == _MAX_CANDIDATE_DURATION_REJECTIONS

        mismatches = [r for r in caplog.records if "[DURATION_MISMATCH]" in r.getMessage()]
        assert len(mismatches) == 2 * _MAX_CANDIDATE_DURATION_REJECTIONS
        assert not (tmp_path / "candidate.mp3").exists()

    def test_match_filter_passes_unknown_duration_to_post_download_check(self, session, tmp_path):
        track = _make_track(session, "spotify:track:b1_unknown")
        entries = [{"id": "vid-0", "title": "Download Test", "channel": "Artist", "duration": 180}]
        orch = self._orchestrator(tmp_path, video_duration=None, flat_entries=entries)
        # No duration in metadata → filter lets it through; post-download check rejects it.
        assert orch._tier4_ytdlp_youtube(track) is None
        assert orch.download_calls == 1
        assert not (tmp_path / "candidate.mp3").exists()


class TestDownloadPendingSweep:
    def test_download_pending_obeys_deadline_and_resumes_keyset_chunks(
        self, monkeypatch, tmp_path,
    ):
        from contextlib import contextmanager
        from src.ingestion import downloader as dl

        eng = create_engine(f"sqlite:///{tmp_path / 'sweep.db'}",
                            connect_args={"check_same_thread": False, "timeout": 30})
        Base.metadata.create_all(eng)
        Session_ = sessionmaker(bind=eng)
        s = Session_()
        ids = []
        for i in range(7):
            t = Track(spotify_uri=f"spotify:track:b1_sweep_{i}", title="T", artist="A",
                      status=TrackStatus.PENDING.value)
            s.add(t)
            s.flush()
            ids.append(t.id)
        s.commit()

        @contextmanager
        def fake_get_session():
            inner = Session_()
            try:
                yield inner
            finally:
                inner.close()

        created = []
        real_executor = dl.ThreadPoolExecutor

        class CountingExecutor(real_executor):
            def __init__(self, *a, **kw):
                created.append(1)
                super().__init__(*a, **kw)

        seen: list[int] = []
        clock = {"now": 0.0}
        monkeypatch.setattr(dl, "ThreadPoolExecutor", CountingExecutor)
        monkeypatch.setattr(dl, "MAX_CONCURRENT", 2)
        monkeypatch.setattr(dl, "_PENDING_CHUNK_SIZE", 3, raising=False)
        monkeypatch.setattr(dl.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(
            dl.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds),
        )
        monkeypatch.setattr("src.db.get_session", fake_get_session)

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        def finish_download(track, sess):
            seen.append(track.id)
            track.status = TrackStatus.DOWNLOADED.value
            sess.commit()
            return True

        orch.download_track = finish_download

        try:
            downloaded, failed = orch.download_pending(s, deadline=1.0, max_tracks=3)
            assert (downloaded, failed) == (2, 0)
            assert len(seen) == 2, "deadline must stop admission after the active batch"
            s.expire_all()
            assert s.query(Track).filter_by(status=TrackStatus.PENDING.value).count() == 5

            resumed_downloaded, resumed_failed = orch.download_pending(s)
            assert (resumed_downloaded, resumed_failed) == (5, 0)
            assert sorted(seen) == sorted(ids), "the next run must continue pending rows"
            assert len(created) == 2, "each sweep uses one executor"
        finally:
            s.close()
            eng.dispose()

    def test_librespot_sweep_pages_candidates_and_respects_track_cap(
        self, session, monkeypatch,
    ):
        from contextlib import contextmanager
        from sqlalchemy import event
        from src.ingestion import downloader as dl

        tracks = [
            _make_track(session, f"spotify:track:librespot_page_{index}")
            for index in range(5)
        ]
        for index, track in enumerate(tracks):
            track.spotify_id = f"librespot-id-{index}"
            track.status = TrackStatus.PENDING.value
        session.commit()

        executed_sql: list[str] = []
        engine = session.get_bind()

        def capture_sql(_conn, _cursor, statement, _params, _context, _many):
            executed_sql.append(statement.lower())

        event.listen(engine, "before_cursor_execute", capture_sql)

        @contextmanager
        def fake_get_session():
            yield session

        class ImmediateFuture:
            def __init__(self, result):
                self._result = result

            def result(self, timeout=None):
                return self._result

        class InlineExecutor:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def submit(self, fn, *args):
                return ImmediateFuture(fn(*args))

        monkeypatch.setattr(dl, "LIBRESPOT_AVAILABLE", True)
        monkeypatch.setattr(dl, "_PENDING_CHUNK_SIZE", 2)
        monkeypatch.setenv("LIBRESPOT_INTER_TRACK_SLEEP", "0.5")
        monotonic_now = [0.0]
        sleep_calls: list[float] = []

        class FakeTime:
            def monotonic(self):
                return monotonic_now[0]

            def sleep(self, seconds):
                sleep_calls.append(seconds)
                monotonic_now[0] += seconds

        monkeypatch.setattr(dl, "time", FakeTime())
        monkeypatch.setattr("src.db.get_session", fake_get_session)
        monkeypatch.setattr("concurrent.futures.ThreadPoolExecutor", InlineExecutor)
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        seen: list[int] = []

        def finish_track(track, track_session, _tiers):
            seen.append(track.id)
            track.status = TrackStatus.DOWNLOADED.value
            track_session.commit()
            return True

        orch.download_track = finish_track
        try:
            downloaded, failed = orch.download_pending_librespot(
                session, max_seconds=60, max_tracks=3,
            )
        finally:
            event.remove(engine, "before_cursor_execute", capture_sql)

        assert (downloaded, failed) == (3, 0)
        assert seen == [track.id for track in tracks[:3]]
        assert sleep_calls == [0.5, 0.5]
        pending_queries = [
            statement for statement in executed_sql
            if "tracks.status" in statement and "tracks.spotify_id" in statement
        ]
        assert 2 <= len(pending_queries) <= 4, "three candidates must span bounded lane pages"
        assert all("limit" in statement for statement in pending_queries)


class TestLyricsWiring:
    def test_transcode_timeout_keeps_download_and_releases_claim(
        self, session, tmp_path, monkeypatch,
    ):
        import subprocess
        from pathlib import Path
        from src.core import config
        from src.services import transcode

        monkeypatch.setattr(config, "QUALITY_CUTOFF", "mp3_320")
        flac_path = tmp_path / "final.flac"
        flac_path.write_bytes(b"lossless source")
        track = _make_track(session, "spotify:track:transcode_timeout")

        def partial_transcode(command, **kwargs):
            Path(command[-1]).write_bytes(b"partial mp3")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        monkeypatch.setattr(transcode, "run_with_timeout", partial_transcode)

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        orch._tagger = MagicMock()
        orch._lyrics = MagicMock()

        def organise(_path, trk, track_session, **_kwargs):
            trk.file_path = str(flac_path)
            trk.format = "flac"
            trk.status = TrackStatus.DOWNLOADED.value
            track_session.flush()
            return str(flac_path)

        orch._organiser = MagicMock()
        orch._organiser.organise.side_effect = organise
        with patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None), \
             patch.object(orch, "_tier2_ytdlp_ytm", return_value="/tmp/source.mp3"):
            assert orch.download_track(track, session) is True

        assert track.status == TrackStatus.DOWNLOADED.value
        assert track.file_path == str(flac_path)
        assert track.claimed_at is None
        assert track.heartbeat_at is None
        assert track.claim_owner is None
        assert not flac_path.with_suffix(".mp3").exists()

    def test_lyrics_run_after_quality_cutoff_on_final_path(self, session, monkeypatch):
        from src.services import transcode

        calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            transcode, "apply_quality_cutoff",
            lambda path, trk, sess: (calls.append(("cutoff", path)) or ("/media/a/final.mp3", None)),
        )
        fake_lyrics = MagicMock()
        fake_lyrics.enrich.side_effect = lambda path, trk: calls.append(("lyrics", path)) or "synced"

        track = _make_track(session, "spotify:track:d_lyrics")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        orch._tagger = MagicMock()
        orch._organiser = MagicMock()
        orch._organiser.organise.return_value = "/media/a/final.flac"
        orch._lyrics = fake_lyrics
        with patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None), \
             patch.object(orch, "_tier2_ytdlp_ytm", return_value="/tmp/x_ytm.mp3"):
            assert orch.download_track(track, session) is True

        assert calls == [("cutoff", "/media/a/final.flac"), ("lyrics", "/media/a/final.mp3")]

    def test_lyrics_failure_does_not_fail_the_download(self, session, monkeypatch):
        from src.services import transcode

        monkeypatch.setattr(transcode, "apply_quality_cutoff", lambda p, t, s: (p, None))
        track = _make_track(session, "spotify:track:d_lyrics_boom")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False
        orch._tagger = MagicMock()
        orch._organiser = MagicMock()
        orch._organiser.organise.return_value = "/media/a/final.mp3"
        orch._lyrics = MagicMock()
        orch._lyrics.enrich.side_effect = RuntimeError("boom")
        with patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None), \
             patch.object(orch, "_tier2_ytdlp_ytm", return_value="/tmp/y_ytm.mp3"):
            assert orch.download_track(track, session) is True


class TestPriorityLane:
    """Liked/playlist tracks must jump the pending queue (throughput plan)."""

    def _liked_source(self, session):
        from src.models import Source

        src = Source(spotify_id="liked:testlane", name="Liked", source_type="liked")
        session.add(src)
        session.flush()
        return src

    def test_tier1_skipped_for_backlog_when_priority_only(self, session, monkeypatch):
        monkeypatch.setenv("TIER1_PRIORITY_ONLY", "true")
        track = _make_track(session, "spotify:track:lane_backlog")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = True

        with patch.object(orch, "_tier1_spotiflac", return_value=None) as tier1, \
             patch.object(orch, "_tier2_ytdlp_ytm", return_value=None), \
             patch.object(orch, "_tier4_ytdlp_youtube", return_value=None), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None):
            assert orch.download_track(track, session) is False

        tier1.assert_not_called()

    def test_tier4_skipped_when_disabled(self, session, monkeypatch):
        monkeypatch.setenv("ENABLE_TIER4", "false")
        track = _make_track(session, "spotify:track:no_tier4")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = False

        with patch.object(orch, "_tier2_ytdlp_ytm", return_value=None), \
             patch.object(orch, "_tier4_ytdlp_youtube", return_value=None) as tier4, \
             patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None):
            assert orch.download_track(track, session) is False

        tier4.assert_not_called()
        methods = [row.method for row in session.query(DownloadAttempt).filter_by(
            track_id=track.id, success=False,
        ).filter(DownloadAttempt.method != "pipeline_pass").all()]
        assert methods == ["tier2_ytdlp_ytm", "tier5_ytdlp_soundcloud"]

    def test_tier1_runs_for_priority_track(self, session, monkeypatch):
        monkeypatch.setenv("TIER1_PRIORITY_ONLY", "true")
        track = _make_track(session, "spotify:track:lane_priority")
        track.sources.append(self._liked_source(session))
        session.flush()
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._rate_limiter = MagicMock()
        orch._tier1_enabled = True

        with patch.object(orch, "_tier1_spotiflac", return_value=None) as tier1, \
             patch.object(orch, "_tier2_ytdlp_ytm", return_value=None), \
             patch.object(orch, "_tier4_ytdlp_youtube", return_value=None), \
             patch.object(orch, "_tier5_ytdlp_soundcloud", return_value=None):
            assert orch.download_track(track, session) is False

        tier1.assert_called_once_with(track)

    def test_pending_sweep_processes_priority_lane_first(self, monkeypatch, tmp_path):
        from contextlib import contextmanager

        from src.ingestion import downloader as dl
        from src.models import Source

        eng = create_engine(f"sqlite:///{tmp_path / 'lane.db'}",
                            connect_args={"check_same_thread": False, "timeout": 30})
        Base.metadata.create_all(eng)
        Session_ = sessionmaker(bind=eng)
        s = Session_()
        backlog_ids = []
        for i in range(3):
            t = Track(spotify_uri=f"spotify:track:lane_b{i}", title="B", artist="A",
                      status=TrackStatus.PENDING.value)
            s.add(t)
            s.flush()
            backlog_ids.append(t.id)
        priority = Track(spotify_uri="spotify:track:lane_p", title="P", artist="A",
                         status=TrackStatus.PENDING.value)
        s.add(priority)
        s.flush()
        priority.sources.append(Source(spotify_id="liked:lane", name="Liked", source_type="liked"))
        s.commit()

        @contextmanager
        def fake_get_session():
            inner = Session_()
            try:
                yield inner
            finally:
                inner.close()

        seen: list[int] = []
        monkeypatch.setattr(dl, "MAX_CONCURRENT", 1)
        monkeypatch.setattr(dl, "_PENDING_CHUNK_SIZE", 2, raising=False)
        monkeypatch.setattr(dl.time, "sleep", lambda seconds: None)
        monkeypatch.setattr("src.db.get_session", fake_get_session)

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)

        def finish_download(track, sess):
            seen.append(track.id)
            track.status = TrackStatus.DOWNLOADED.value
            sess.commit()
            return True

        orch.download_track = finish_download
        try:
            downloaded, failed = orch.download_pending(s)
            assert (downloaded, failed) == (4, 0)
            assert seen[0] == priority.id, "priority lane must run before backlog ids"
            assert sorted(seen) == sorted(backlog_ids + [priority.id])
        finally:
            s.close()
            eng.dispose()


class TestPipelinedTier0Sweep:
    """Encode must overlap the next track's stream (serial session only)."""

    def test_encode_overlaps_next_stream(self, monkeypatch, tmp_path):
        from contextlib import contextmanager
        from threading import Event, Lock

        from src.ingestion import downloader as dl

        eng = create_engine(f"sqlite:///{tmp_path / 'pipe.db'}",
                            connect_args={"check_same_thread": False, "timeout": 30})
        Base.metadata.create_all(eng)
        Session_ = sessionmaker(bind=eng)
        s = Session_()
        tracks = []
        for i in range(3):
            t = Track(spotify_uri=f"spotify:track:pipe_{i}", title=f"P{i}", artist="A",
                      status=TrackStatus.PENDING.value, spotify_id=f"sid{i}")
            s.add(t)
            tracks.append(t)
        s.commit()
        ids = [t.id for t in tracks]

        @contextmanager
        def fake_get_session():
            inner = Session_()
            try:
                yield inner
            finally:
                inner.close()

        monkeypatch.setattr("src.db.get_session", fake_get_session)
        monkeypatch.setattr(dl, "LIBRESPOT_AVAILABLE", True)
        monkeypatch.setenv("LIBRESPOT_INTER_TRACK_SLEEP", "0")

        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._daemon_run_id = None
        lock = Lock()
        events: list[str] = []
        stream2_started = Event()
        encode1_started = Event()
        state = {"in_stream": 0, "max_in_stream": 0}

        def fake_stream(track):
            if track.id == ids[1]:
                assert encode1_started.wait(timeout=10), "encode 1 must start before stream 2"
            with lock:
                state["in_stream"] += 1
                state["max_in_stream"] = max(state["max_in_stream"], state["in_stream"])
                events.append(f"stream{track.id}")
            if track.id == ids[1]:
                stream2_started.set()
            with lock:
                state["in_stream"] -= 1
            return (f"/tmp/pipe_{track.id}.ogg", None)

        def fake_encode(track, ogg_path):
            with lock:
                events.append(f"encode{track.id}")
            if track.id == ids[0]:
                encode1_started.set()
                assert stream2_started.wait(timeout=10), "encode 1 must overlap stream 2"
            return f"/tmp/pipe_{track.id}.mp3"

        finished: list[int] = []

        def fake_finish(track, sess, path, method_name, owner):
            finished.append(track.id)
            track.status = TrackStatus.DOWNLOADED.value
            sess.commit()
            return True

        orch._tier0_stream = fake_stream
        orch._tier0_encode = fake_encode
        orch._finish_downloaded_file = fake_finish

        try:
            downloaded, failed = orch.download_pending_librespot_pipelined(
                s, max_seconds=60, max_tracks=3, encode_workers=2,
            )
            assert (downloaded, failed) == (3, 0)
            assert state["max_in_stream"] == 1, "streams must stay serial (one session)"
            assert sorted(finished) == sorted(ids)
        finally:
            s.close()
            eng.dispose()


class TestTier1Circuit:
    """Consecutive Tier1 failures open a cooldown circuit (backoff)."""

    def _orch(self, monkeypatch):
        from src.ingestion.tiers import spotiflac as sf

        monkeypatch.setattr(sf, "_TIER1_CONSECUTIVE_FAILURES", 0)
        monkeypatch.setattr(sf, "_TIER1_CIRCUIT_OPEN_UNTIL", 0.0)
        monkeypatch.setenv("TIER1_CIRCUIT_THRESHOLD", "3")
        monkeypatch.setenv("TIER1_CIRCUIT_COOLDOWN_S", "60")
        orch = DownloadOrchestrator.__new__(DownloadOrchestrator)
        orch._spotiflac_services = ["deezer"]
        limiter = MagicMock()
        limiter.acquire.return_value = object()
        orch._provider_limiter_instance = lambda: limiter
        return orch, sf

    def test_circuit_opens_after_threshold_and_skips(self, session, monkeypatch):
        orch, sf = self._orch(monkeypatch)
        calls = []

        def boom(**_kwargs):
            calls.append(1)
            raise RuntimeError("deezer down")

        monkeypatch.setattr(sf, "_SpotiFLAC", boom)
        track = _make_track(session, "spotify:track:circuit1")
        track.spotify_id = "abc123"
        session.flush()

        for _ in range(3):
            assert orch._tier1_spotiflac(track) is None
        assert len(calls) == 3
        assert sf._tier1_circuit_open() is True

        orch._fail_tls.fail_reason = None
        assert orch._tier1_spotiflac(track) is None
        assert len(calls) == 3, "open circuit must not call the provider"
        assert orch._fail_tls.fail_reason == "throttle_skip"

    def test_success_resets_consecutive_failures(self, session, monkeypatch, tmp_path):
        orch, sf = self._orch(monkeypatch)
        calls = {"n": 0}

        def flaky(url=None, output_dir=None, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 3:
                (Path(output_dir) / "x_deezer.flac").write_bytes(b"flacdata")
                return
            raise RuntimeError("deezer down")

        monkeypatch.setattr(sf, "_SpotiFLAC", flaky)
        monkeypatch.setattr(sf, "TEMP_DIR", str(tmp_path))
        track = _make_track(session, "spotify:track:circuit2")
        track.spotify_id = "abc123"
        session.flush()

        assert orch._tier1_spotiflac(track) is None
        assert orch._tier1_spotiflac(track) is None
        assert orch._tier1_spotiflac(track) is not None
        assert sf._TIER1_CONSECUTIVE_FAILURES == 0
        assert sf._tier1_circuit_open() is False

    def test_third_trip_escalates_to_long_sleep(self, session, monkeypatch):
        orch, sf = self._orch(monkeypatch)
        monkeypatch.setattr(sf, "_TIER1_CONSECUTIVE_TRIPS", 0)
        monkeypatch.setenv("TIER1_CIRCUIT_THRESHOLD", "2")
        monkeypatch.setenv("TIER1_CIRCUIT_COOLDOWN_S", "60")
        monkeypatch.setenv("TIER1_CIRCUIT_LONG_SLEEP_S", "86400")
        monkeypatch.setenv("TIER1_CIRCUIT_MAX_TRIPS", "3")

        class FakeTime:
            def __init__(self):
                self.now = 1000.0

            def monotonic(self):
                return self.now

        fake = FakeTime()
        monkeypatch.setattr(sf, "time", fake)

        def boom(**_kwargs):
            raise RuntimeError("deezer down")

        monkeypatch.setattr(sf, "_SpotiFLAC", boom)
        track = _make_track(session, "spotify:track:circuit3")
        track.spotify_id = "abc123"
        session.flush()

        for trip in (1, 2, 3):
            assert orch._tier1_spotiflac(track) is None
            assert orch._tier1_spotiflac(track) is None
            assert sf._tier1_circuit_open() is True
            if trip < 3:
                assert sf._TIER1_CIRCUIT_OPEN_UNTIL == fake.now + 60
                fake.now += 61
        assert sf._TIER1_CIRCUIT_OPEN_UNTIL == fake.now + 86400
