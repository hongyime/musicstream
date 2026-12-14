from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.models import (
    Base,
    ListenHistoryEvent,
    ListenHistorySyncRun,
    Track,
    TrackStatus,
)
from src.discovery.listenbrainz_history import ListenBrainzHistoryImporter, create_sync_run


@pytest.fixture
def factory(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'listen-history.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


class FakeResponse:
    def __init__(
        self,
        listens: list[dict[str, Any]],
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._listens = listens
        self.status_code = status_code
        self.headers = headers or {}

    def json(self) -> dict[str, Any]:
        return {"payload": {"listens": self._listens}}


class ChallengeResponse:
    status_code = 200
    headers = {"Content-Type": "text/html; charset=utf-8"}
    text = "<!DOCTYPE html><title>Verifying your browser</title>"

    def json(self) -> dict[str, Any]:
        raise ValueError("No JSON")


class ChallengeThenHttpSession:
    """First call gets the browser-challenge page, later calls delegate."""

    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self._delegate = FakeHttpSession(pages)
        self.calls = 0

    def get(self, url: str, *, params: dict[str, Any], timeout: float):
        self.calls += 1
        if self.calls == 1:
            return ChallengeResponse()
        return self._delegate.get(url, params=params, timeout=timeout)


class AlwaysChallengeHttpSession:
    def __init__(self) -> None:
        self.calls = 0

    def get(self, url: str, *, params: dict[str, Any], timeout: float):
        self.calls += 1
        return ChallengeResponse()


class FakeHttpSession:
    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, *, params: dict[str, Any], timeout: float) -> FakeResponse:
        assert "alice" in url
        assert timeout == 30
        self.calls.append(dict(params))
        page_index = min(len(self.calls) - 1, len(self.pages) - 1)
        return FakeResponse(self.pages[page_index])


class FakeRateLimiter:
    def __init__(self) -> None:
        self.waits: list[tuple[str, int, float]] = []
        self.successes = 0
        self.failures = 0

    def is_healthy(self, service: str) -> bool:
        assert service == "listenbrainz"
        return True

    def wait(self, service: str, attempt: int, retry_after: float = 0) -> None:
        self.waits.append((service, attempt, retry_after))

    def record_success(self, service: str) -> None:
        assert service == "listenbrainz"
        self.successes += 1

    def record_failure(self, service: str) -> None:
        assert service == "listenbrainz"
        self.failures += 1


class FakeAdaptiveLimiter:
    def __init__(self) -> None:
        self.providers: list[str] = []

    def observe_call(self, provider: str, callback, *args, **kwargs):
        self.providers.append(provider)
        return callback(*args, **kwargs)


def _listen(listened_at: int, title: str, mbid: str | None = None) -> dict[str, Any]:
    return {
        "listened_at": listened_at,
        "inserted_at": listened_at + 10,
        "track_metadata": {
            "track_name": title,
            "artist_name": "Artist",
            "release_name": "Album",
            "additional_info": {"recording_mbid": mbid} if mbid else {},
        },
    }


def _run(session, now: datetime) -> ListenHistorySyncRun:
    run = ListenHistorySyncRun(
        status="running",
        cursor_max_ts=int(now.timestamp()) + 1,
        cutoff_ts=int((now - timedelta(days=30)).timestamp()),
        started_at=now,
    )
    session.add(run)
    session.flush()
    return run


def _expired_event(session, cutoff_ts: int) -> None:
    session.add(ListenHistoryEvent(
        source_event_key="expired-event",
        listened_at=datetime.fromtimestamp(cutoff_ts - 1, timezone.utc),
        track_name="Old listen",
        artist_name="Artist",
    ))
    session.flush()


def _importer(
    factory,
    http,
    *,
    now,
    page_size=2,
    max_pages=10,
    rate_limiter=None,
    adaptive_limiter=None,
):
    return ListenBrainzHistoryImporter(
        session_factory=factory.begin,
        http_session=http,
        rate_limiter=rate_limiter or FakeRateLimiter(),
        adaptive_limiter=adaptive_limiter or FakeAdaptiveLimiter(),
        username="alice",
        clock=lambda: now,
        page_size=page_size,
        max_pages=max_pages,
    )


def test_complete_sync_is_idempotent_and_prunes_only_after_full_window(factory):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    cutoff_ts = int((now - timedelta(days=30)).timestamp())
    page_one = [
        _listen(int(now.timestamp()) - 10, "Newer", "mbid-newer"),
        _listen(int(now.timestamp()) - 20, "Older", "mbid-older"),
    ]
    http = FakeHttpSession([page_one, [_listen(cutoff_ts - 1, "Expired")]])
    track = Track(
        spotify_uri="mb:mbid-newer",
        title="Newer",
        artist="Artist",
        status=TrackStatus.DOWNLOADED.value,
        cover_art_source="none",
    )
    with factory.begin() as session:
        session.add(track)
        run = _run(session, now)
        _expired_event(session, cutoff_ts)
        run_id = run.id

    importer = _importer(factory, http, now=now)
    result = importer.sync_run(run_id)
    with factory.begin() as session:
        run = session.get(ListenHistorySyncRun, run_id)
        events = session.query(ListenHistoryEvent).order_by(ListenHistoryEvent.listened_at).all()
        assert run.status == "completed"
        assert run.pages_processed == 2
        assert len(events) == 2
        matched = next(event for event in events if event.track_name == "Newer")
        assert matched.track_id == track.id
        assert all(
            (event.listened_at.replace(tzinfo=timezone.utc) if event.listened_at.tzinfo is None else event.listened_at)
            >= datetime.fromtimestamp(cutoff_ts, timezone.utc)
            for event in events
        )
    assert result["status"] == "completed"
    assert http.calls[0]["count"] == 2
    assert http.calls[1]["max_ts"] == int(now.timestamp()) - 20

    with factory.begin() as session:
        repeated_run = _run(session, now)
        repeated_id = repeated_run.id
    repeated = _importer(factory, FakeHttpSession([page_one, [_listen(cutoff_ts - 1, "Expired")]]), now=now)
    repeated.sync_run(repeated_id)
    with factory.begin() as session:
        assert session.query(ListenHistoryEvent).count() == 2


def test_reimport_dedupes_despite_changed_additional_info(factory):
    import copy

    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    ts = int(now.timestamp()) - 60
    first = _listen(ts, "Song")
    enriched = copy.deepcopy(first)
    enriched["inserted_at"] = ts + 999
    enriched["track_metadata"]["additional_info"] = {
        "origin_url": "https://example.invalid/watch",
        "tags": ["enriched-later"],
    }

    with factory.begin() as session:
        run1 = _run(session, now)
        run1_id = run1.id
    assert _importer(factory, FakeHttpSession([[first]]), now=now).sync_run(run1_id)["status"] == "completed"

    with factory.begin() as session:
        run2 = _run(session, now)
        run2_id = run2.id
    result = _importer(factory, FakeHttpSession([[enriched]]), now=now).sync_run(run2_id)
    assert result["status"] == "completed"
    assert result["events_imported"] == 0
    with factory.begin() as session:
        assert session.query(ListenHistoryEvent).count() == 1


def test_page_limit_resumes_and_preserves_old_rows_until_complete(factory):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    cutoff_ts = int((now - timedelta(days=30)).timestamp())
    page_one = [
        _listen(int(now.timestamp()) - 10, "First"),
        _listen(int(now.timestamp()) - 20, "Second"),
    ]
    http = FakeHttpSession([page_one, [_listen(cutoff_ts - 1, "Expired")]])
    with factory.begin() as session:
        run = _run(session, now)
        _expired_event(session, cutoff_ts)
        run_id = run.id

    first = _importer(factory, http, now=now, max_pages=1)
    assert first.sync_run(run_id)["status"] == "partial"
    with factory.begin() as session:
        run = session.get(ListenHistorySyncRun, run_id)
        assert run.cursor_max_ts == int(now.timestamp()) - 20
        assert session.query(ListenHistoryEvent).count() == 3

    resumed = _importer(factory, http, now=now, max_pages=1)
    assert resumed.sync_run(run_id)["status"] == "completed"
    with factory.begin() as session:
        assert session.query(ListenHistoryEvent).count() == 2


def test_network_failure_resumes_from_last_committed_page(factory):
    class FailsAfterFirstPage:
        def __init__(self, first_page):
            self.first_page = first_page
            self.calls = 0

        def get(self, url: str, *, params: dict[str, Any], timeout: float):
            self.calls += 1
            if self.calls == 1:
                return FakeResponse(self.first_page)
            raise requests.Timeout("transient failure")

    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    cutoff_ts = int((now - timedelta(days=30)).timestamp())
    page_one = [
        _listen(int(now.timestamp()) - 10, "First"),
        _listen(int(now.timestamp()) - 20, "Second"),
    ]
    failed_http = FailsAfterFirstPage(page_one)
    with factory.begin() as session:
        run = _run(session, now)
        _expired_event(session, cutoff_ts)
        run_id = run.id

    first = _importer(factory, failed_http, now=now)
    assert first.sync_run(run_id)["status"] == "partial"
    with factory.begin() as session:
        run = session.get(ListenHistorySyncRun, run_id)
        assert run.cursor_max_ts == int(now.timestamp()) - 20
        assert run.pages_processed == 1
        assert session.query(ListenHistoryEvent).count() == 3

    final_page = [_listen(cutoff_ts - 1, "Expired")]
    resumed_http = FakeHttpSession([final_page])
    resumed = _importer(factory, resumed_http, now=now)
    assert resumed.sync_run(run_id)["status"] == "completed"
    assert resumed_http.calls[0]["max_ts"] == int(now.timestamp()) - 20
    with factory.begin() as session:
        assert session.query(ListenHistoryEvent).count() == 2


def test_rate_limit_retry_uses_retry_after_and_adaptive_limiter(factory):
    class RateLimitedHttp:
        def __init__(self):
            self.calls = 0

        def get(self, url: str, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return FakeResponse(
                    [],
                    status_code=429,
                    headers={"Retry-After": "2"},
                )
            return FakeResponse([])

    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    http = RateLimitedHttp()
    rate_limiter = FakeRateLimiter()
    adaptive_limiter = FakeAdaptiveLimiter()
    with factory.begin() as session:
        run = _run(session, now)
        run_id = run.id

    importer = _importer(
        factory,
        http,
        now=now,
        rate_limiter=rate_limiter,
        adaptive_limiter=adaptive_limiter,
    )
    assert importer.sync_run(run_id)["status"] == "completed"
    assert rate_limiter.waits[0] == ("listenbrainz", 0, 2.0)
    assert adaptive_limiter.providers == ["listenbrainz", "listenbrainz"]


def test_same_second_page_boundary_is_incomplete_and_does_not_prune(factory):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    cutoff_ts = int((now - timedelta(days=30)).timestamp())
    tied_ts = int(now.timestamp()) - 10
    initial_cursor = int(now.timestamp()) + 1
    http = FakeHttpSession([[_listen(tied_ts, "One"), _listen(tied_ts, "Two")]])
    with factory.begin() as session:
        run = _run(session, now)
        _expired_event(session, cutoff_ts)
        run_id = run.id

    importer = _importer(factory, http, now=now)
    assert importer.sync_run(run_id)["status"] == "partial"
    with factory.begin() as session:
        run = session.get(ListenHistorySyncRun, run_id)
        assert run.cursor_max_ts == initial_cursor
        assert run.last_error == "timestamp_boundary_ambiguous"
        assert session.query(ListenHistoryEvent).count() == 3


def test_fresh_run_supersedes_ambiguous_partial(factory):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    tied_ts = int(now.timestamp()) - 10
    http = FakeHttpSession([[_listen(tied_ts, "One"), _listen(tied_ts, "Two")]])
    with factory.begin() as session:
        run = _run(session, now)
        run_id = run.id

    assert _importer(factory, http, now=now).sync_run(run_id)["status"] == "partial"

    later = now + timedelta(minutes=1)
    with factory.begin() as session:
        fresh = create_sync_run(session, now=later)
        fresh_id = fresh.id
        session.commit()
    assert fresh_id != run_id

    http2 = FakeHttpSession([
        [_listen(tied_ts - 10, "Three"), _listen(tied_ts - 20, "Four")],
        [],
    ])
    assert _importer(factory, http2, now=later).sync_run(fresh_id)["status"] == "completed"
    with factory.begin() as session:
        old = session.get(ListenHistorySyncRun, run_id)
        assert old.status == "partial"
        assert old.last_error == "timestamp_boundary_ambiguous"
        titles = {
            row[0] for row in session.query(ListenHistoryEvent.track_name).all()
        }
    assert titles == {"One", "Two", "Three", "Four"}


def test_invalid_page_order_does_not_advance_cursor_or_prune(factory):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    cutoff_ts = int((now - timedelta(days=30)).timestamp())
    http = FakeHttpSession([
        [
            _listen(int(now.timestamp()) - 20, "Older first"),
            _listen(int(now.timestamp()) - 10, "Newer second"),
        ],
    ])
    with factory.begin() as session:
        run = _run(session, now)
        _expired_event(session, cutoff_ts)
        run_id = run.id

    importer = _importer(factory, http, now=now)
    assert importer.sync_run(run_id)["status"] == "failed"
    with factory.begin() as session:
        run = session.get(ListenHistorySyncRun, run_id)
        assert run.cursor_max_ts == int(now.timestamp()) + 1
        assert run.last_error == "invalid_page_order"
        assert session.query(ListenHistoryEvent).count() == 1


def test_http_failure_preserves_history_and_never_logs_raw_response(factory):
    class FailedHttp:
        def get(self, url: str, **kwargs):
            raise requests.Timeout("Bearer secret-token response payload")

    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    cutoff_ts = int((now - timedelta(days=30)).timestamp())
    with factory.begin() as session:
        run = _run(session, now)
        _expired_event(session, cutoff_ts)
        run_id = run.id

    rate_limiter = FakeRateLimiter()
    adaptive_limiter = FakeAdaptiveLimiter()
    importer = _importer(
        factory,
        FailedHttp(),
        now=now,
        rate_limiter=rate_limiter,
        adaptive_limiter=adaptive_limiter,
    )
    assert importer.sync_run(run_id)["status"] == "failed"
    assert len(rate_limiter.waits) == 2
    assert adaptive_limiter.providers == ["listenbrainz", "listenbrainz", "listenbrainz"]
    with factory.begin() as session:
        run = session.get(ListenHistorySyncRun, run_id)
        assert "secret-token" not in run.last_error
        assert session.query(ListenHistoryEvent).count() == 1


def _committing_get_session(factory):
    from contextlib import contextmanager

    @contextmanager
    def fake_get_session():
        session = factory()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    return fake_get_session


def test_scheduled_history_sync_creates_and_runs_sync(factory, monkeypatch):
    import src.daemon as daemon

    calls: list[int] = []
    monkeypatch.setattr("src.db.get_session", _committing_get_session(factory))
    monkeypatch.setattr(
        "src.daemon._run_listen_history_sync",
        lambda run_id: calls.append(run_id) or {"run_id": run_id, "status": "completed"},
    )

    daemon._scheduled_listen_history_sync()

    assert len(calls) == 1
    daemon._active_listen_history_runs.discard(calls[0])  # mock bypasses the real discard
    with factory() as session:
        run = session.get(ListenHistorySyncRun, calls[0])
        assert run is not None
        assert run.status == "running"


def test_scheduled_history_sync_skips_when_run_active(factory, monkeypatch):
    import src.daemon as daemon

    with factory.begin() as session:
        run = create_sync_run(session)
        run.status = "running"
        running_id = run.id

    calls: list[int] = []
    monkeypatch.setattr("src.db.get_session", _committing_get_session(factory))
    monkeypatch.setattr("src.daemon._run_listen_history_sync", lambda run_id: calls.append(run_id))
    daemon._active_listen_history_runs.add(running_id)
    try:
        daemon._scheduled_listen_history_sync()
    finally:
        daemon._active_listen_history_runs.discard(running_id)

    assert calls == []
    with factory() as session:
        assert session.query(ListenHistorySyncRun).count() == 1


def test_scheduled_history_sync_reclaims_stale_running_run(factory, monkeypatch):
    import src.daemon as daemon

    with factory.begin() as session:
        run = create_sync_run(session)
        run.status = "running"
        stale_id = run.id

    calls: list[int] = []
    monkeypatch.setattr("src.db.get_session", _committing_get_session(factory))
    monkeypatch.setattr(
        "src.daemon._run_listen_history_sync",
        lambda run_id: calls.append(run_id) or {"run_id": run_id, "status": "completed"},
    )

    daemon._scheduled_listen_history_sync()

    assert calls == [stale_id]
    with factory() as session:
        assert session.query(ListenHistorySyncRun).count() == 1


def test_browser_challenge_is_retried_then_sync_completes(factory):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    with factory.begin() as session:
        run = _run(session, now)
        run_id = run.id

    rate_limiter = FakeRateLimiter()
    http = ChallengeThenHttpSession([[_listen(int(now.timestamp()) - 10, "Song")]])
    importer = _importer(factory, http, now=now, rate_limiter=rate_limiter)

    result = importer.sync_run(run_id)

    assert result["status"] == "completed"
    assert result["events_imported"] == 1
    assert http.calls == 2
    assert ("listenbrainz", 0, 15.0) in rate_limiter.waits


def test_persistent_browser_challenge_fails_run_without_partial_import(factory):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    with factory.begin() as session:
        run = _run(session, now)
        run_id = run.id

    rate_limiter = FakeRateLimiter()
    http = AlwaysChallengeHttpSession()
    importer = _importer(factory, http, now=now, rate_limiter=rate_limiter)

    result = importer.sync_run(run_id)

    assert result["status"] == "failed"
    assert result["last_error"] == "browser_challenge"
    assert result["events_imported"] == 0
    assert len(rate_limiter.waits) == 5
    assert rate_limiter.failures == 0
    with factory() as session:
        assert session.query(ListenHistoryEvent).count() == 0
