"""
Tests for musicstream/integrity/checker.py

Correctness properties verified:
  P9: After integrity check, no downloaded track has a missing or corrupt file
  - Missing file → status reset to pending, file_path/sha256 cleared
  - Corrupt file (hash mismatch) → status reset to pending
  - OK file → status unchanged, last_checked_at updated
  - last_checked_at always updated regardless of outcome
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.models import Base, Track, TrackStatus
from src.integrity.checker import IntegrityChecker, IntegrityResult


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


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_downloaded_track(session, uri, file_path, sha256, **kwargs):
    t = Track(
        spotify_uri=uri,
        title=kwargs.get("title", "Song"),
        artist=kwargs.get("artist", "Artist"),
        status=TrackStatus.DOWNLOADED.value,
        file_path=file_path,
        file_sha256=sha256,
        cover_art_source="none",
    )
    session.add(t)
    session.flush()
    return t


# ── IntegrityResult dataclass ─────────────────────────────────────────────────

class TestIntegrityResult:
    def test_default_counts_are_zero(self):
        r = IntegrityResult()
        assert r.missing == 0
        assert r.corrupt == 0
        assert r.ok == 0
        assert r.total_checked == 0


# ── IntegrityChecker.run() ────────────────────────────────────────────────────

class TestIntegrityCheckerRun:
    def test_ok_file_increments_ok_count(self, session):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as f:
            f.write(b"audio data")
            path = f.name
        sha = _sha256(b"audio data")
        try:
            _make_downloaded_track(session, "spotify:track:ok001", path, sha)
            checker = IntegrityChecker()
            result = checker.run(session)
            assert result.ok >= 1
        finally:
            os.unlink(path)

    def test_missing_file_resets_to_pending(self, session):
        """P9: missing file → status=pending, file_path=None, file_sha256=None."""
        track = _make_downloaded_track(
            session,
            "spotify:track:missing001",
            "/nonexistent/path/song.mp3",
            "deadbeef" * 8,
        )
        checker = IntegrityChecker()
        result = checker.run(session)

        assert result.missing >= 1
        assert track.status == TrackStatus.PENDING.value
        assert track.file_path is None
        assert track.file_sha256 is None

    def test_corrupt_file_is_deleted_and_requeued(self, session):
        """P9: hash mismatch cannot leave a stale path or orphan behind."""
        with tempfile.NamedTemporaryFile(delete=False, suffix=".flac") as f:
            f.write(b"original content")
            path = f.name
        wrong_sha = _sha256(b"different content")
        try:
            track = _make_downloaded_track(
                session,
                "spotify:track:corrupt001",
                path,
                wrong_sha,
            )
            checker = IntegrityChecker()
            result = checker.run(session)

            assert result.corrupt >= 1
            assert track.status == TrackStatus.PENDING.value
            assert track.file_path is None
            assert track.file_sha256 is not None
            assert not os.path.exists(path)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_last_checked_at_always_updated(self, session):
        """last_checked_at must be updated even for OK files."""
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as f:
            f.write(b"good audio")
            path = f.name
        sha = _sha256(b"good audio")
        try:
            track = _make_downloaded_track(
                session,
                "spotify:track:checked001",
                path,
                sha,
            )
            assert track.last_checked_at is None
            checker = IntegrityChecker()
            checker.run(session)
            assert track.last_checked_at is not None
        finally:
            os.unlink(path)

    def test_pending_tracks_not_checked(self, session):
        """Only downloaded tracks with file_path are checked."""
        pending = Track(
            spotify_uri="spotify:track:pending_skip",
            title="Pending",
            artist="Artist",
            status=TrackStatus.PENDING.value,
            cover_art_source="none",
        )
        session.add(pending)
        session.flush()

        checker = IntegrityChecker()
        checker.run(session)
        # Pending track should not appear in total_checked
        # (we can't assert exact count due to other tests, but pending track
        #  should still be pending after the check)
        assert pending.status == TrackStatus.PENDING.value

    def test_returns_integrity_result_type(self, session):
        checker = IntegrityChecker()
        result = checker.run(session)
        assert isinstance(result, IntegrityResult)

    def test_total_checked_equals_sum_of_outcomes(self, session):
        checker = IntegrityChecker()
        result = checker.run(session)
        assert result.total_checked == result.ok + result.missing + result.corrupt

    def test_no_downloaded_tracks_returns_zero_counts(self, engine):
        """Fresh session with no downloaded tracks → all zeros."""
        from sqlalchemy.orm import sessionmaker as sm
        Session = sm(bind=engine, expire_on_commit=False)
        sess = Session()
        # Delete all tracks to get a clean slate
        sess.query(Track).delete()
        sess.flush()
        checker = IntegrityChecker()
        result = checker.run(sess)
        assert result.total_checked == 0
        assert result.ok == 0
        assert result.missing == 0
        assert result.corrupt == 0
        sess.rollback()
        sess.close()

    def test_commits_each_integrity_batch(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine, expire_on_commit=False)()
        try:
            for number in range(501):
                _make_downloaded_track(
                    session,
                    f"spotify:track:batch{number}",
                    f"/missing/batch-{number}.mp3",
                    "deadbeef" * 8,
                )
            commits = []
            original_commit = session.commit
            session.commit = lambda: commits.append(True) or original_commit()

            IntegrityChecker().run(session)

            assert len(commits) == 2
        finally:
            session.close()


# ── C2: incremental, resumable integrity runs ─────────────────────────────────

@pytest.fixture
def fresh_session():
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    sess = sessionmaker(bind=eng, expire_on_commit=False)()
    yield sess
    sess.close()
    eng.dispose()


def _real_file_track(session, tmp_path, name, last_checked_at=None, blocked=False):
    from datetime import datetime, timezone  # noqa: F401

    path = tmp_path / f"{name}.mp3"
    path.write_bytes(name.encode())
    t = Track(spotify_uri=f"spotify:track:{name}", title=name, artist="A",
              status=TrackStatus.DOWNLOADED.value, file_path=str(path),
              file_sha256=_sha256(name.encode()), file_size_bytes=len(name),
              last_checked_at=last_checked_at, blocked=blocked, cover_art_source="none")
    session.add(t)
    session.flush()
    return t


class TestIncrementalIntegrity:
    def test_integrity_checker_incremental_nulls_first_and_stat_skip(
        self, fresh_session, tmp_path, monkeypatch,
    ):
        from datetime import datetime, timedelta, timezone
        from src.integrity import checker as checker_mod

        session = fresh_session
        old = datetime.now(timezone.utc) - timedelta(days=10)
        older = datetime.now(timezone.utc) - timedelta(days=20)
        t_old = _real_file_track(session, tmp_path, "old", last_checked_at=old)
        t_new1 = _real_file_track(session, tmp_path, "never1")
        t_new2 = _real_file_track(session, tmp_path, "never2")
        t_older = _real_file_track(session, tmp_path, "older", last_checked_at=older)
        session.commit()

        hashed: list[str] = []
        real_sha = checker_mod.compute_sha256
        monkeypatch.setattr(checker_mod, "compute_sha256",
                            lambda p: hashed.append(Path(p).stem) or real_sha(p))

        first = IntegrityChecker().run(session, max_tracks=2)
        assert first.total_checked == 2
        assert hashed == ["never1", "never2"], "never-checked rows first, then by id"

        hashed.clear()
        second = IntegrityChecker().run(session, max_tracks=2)
        assert hashed == ["older", "old"], "then the stalest last_checked_at"
        assert second.ok == 2

        # Stat-assisted: unchanged size and mtime older than last check → no hash.
        hashed.clear()
        monkeypatch.setenv("INTEGRITY_STAT_ASSISTED", "true")
        third = IntegrityChecker().run(session)
        assert third.total_checked == 4 and third.ok == 4
        assert hashed == []

        hashed.clear()
        IntegrityChecker().run(session, full_hash=True)
        assert sorted(hashed) == ["never1", "never2", "old", "older"]
        assert {t.status for t in (t_old, t_new1, t_new2, t_older)} == {TrackStatus.DOWNLOADED.value}

    def test_incremental_run_never_revisits_rows_across_batch_commits(
        self, fresh_session, tmp_path, monkeypatch,
    ):
        from src.integrity import checker as checker_mod

        session = fresh_session
        for i in range(5):
            _real_file_track(session, tmp_path, f"t{i}")
        _real_file_track(session, tmp_path, "blocked", blocked=True)
        session.commit()
        monkeypatch.setattr(checker_mod, "COMMIT_BATCH_SIZE", 2)
        hashed: list[str] = []
        real_sha = checker_mod.compute_sha256
        monkeypatch.setattr(checker_mod, "compute_sha256",
                            lambda p: hashed.append(Path(p).stem) or real_sha(p))

        result = IntegrityChecker().run(session)

        assert sorted(hashed) == [f"t{i}" for i in range(5)], "each row hashed exactly once"
        assert result.ok == 5 and result.skipped == 1 and result.total_checked == 6

    def test_stat_assist_still_hashes_when_size_changed(self, fresh_session, tmp_path, monkeypatch):
        from datetime import datetime, timedelta, timezone
        from src.integrity import checker as checker_mod

        session = fresh_session
        t = _real_file_track(session, tmp_path, "grown",
                             last_checked_at=datetime.now(timezone.utc) - timedelta(hours=1))
        day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).timestamp()
        os.utime(t.file_path, (day_ago, day_ago))  # mtime predates the last check
        t.file_size_bytes = 1  # ...but the recorded size no longer matches
        session.commit()
        monkeypatch.setenv("INTEGRITY_STAT_ASSISTED", "true")
        hashed: list[str] = []
        real_sha = checker_mod.compute_sha256
        monkeypatch.setattr(checker_mod, "compute_sha256",
                            lambda p: hashed.append(Path(p).stem) or real_sha(p))

        IntegrityChecker().run(session)

        assert hashed == ["grown"]


@pytest.mark.parametrize("env_value, expected", [(None, None), ("2000", 2000), ("0", None), ("junk", None)])
def test_integrity_check_task_reads_max_tracks_env(monkeypatch, env_value, expected):
    from contextlib import contextmanager
    import src.db
    from src.core import tasks
    from src.integrity import checker as checker_mod

    seen = {}

    def fake_run(self, session, *, max_tracks=None, full_hash=False):
        seen["max_tracks"] = max_tracks
        return IntegrityResult()

    @contextmanager
    def fake_session():
        yield object()

    monkeypatch.setattr(checker_mod.IntegrityChecker, "run", fake_run)
    monkeypatch.setattr(src.db, "get_session", fake_session)
    if env_value is None:
        monkeypatch.delenv("INTEGRITY_MAX_TRACKS", raising=False)
    else:
        monkeypatch.setenv("INTEGRITY_MAX_TRACKS", env_value)

    tasks.integrity_check()

    assert seen["max_tracks"] == expected
