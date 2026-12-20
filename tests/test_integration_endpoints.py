import asyncio
import os
import subprocess
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from src.api.pages import OPS
from src.models import Base, DownloadAttempt, DownloadAttemptAggregate, Track

TEST_TOKEN = "test_token_123"
pytestmark = pytest.mark.asyncio

@pytest.fixture()
def forbid_external_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    forbidden = Mock(side_effect=AssertionError(
        "Endpoint fixture must not launch a daemon or connect to a live database"
    ))
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr("src.db.wait_for_db", forbidden)
    monkeypatch.setattr("src.db.run_migrations", forbidden)


@pytest_asyncio.fixture()
async def api_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, forbid_external_startup: None,
) -> AsyncIterator[AsyncClient]:
    import src.daemon as daemon
    import src.db as db

    engine = create_engine(f"sqlite:///{tmp_path / 'endpoints.db'}")
    try:
        Base.metadata.create_all(engine)
        monkeypatch.setattr(db, "_engine", engine)
        monkeypatch.setattr(db, "_session_factory", sessionmaker(bind=engine))
        monkeypatch.setattr(daemon, "DAEMON_API_TOKEN", TEST_TOKEN)
        monkeypatch.setattr("src.core.config.DAEMON_API_TOKEN", TEST_TOKEN)
        # ASGITransport exercises routes without production DB/scheduler lifespan.
        async with AsyncClient(
            transport=ASGITransport(app=daemon.app), base_url="http://test",
        ) as client:
            yield client
    finally:
        engine.dispose()

def get_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}", "Content-Type": "application/json"}

@pytest.mark.integration
async def test_validate_invalid_tracks(api_client: AsyncClient) -> None:
    resp = await api_client.post(
        "/admin/validate-invalid-tracks", headers=get_headers(),
    )
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    assert resp.json() == {
        "summary": {"checked": 0, "updated": 0, "marked_not_found": 0, "errors": 0}
    }

@pytest.mark.integration
async def test_cleanup_invalid_tracks_is_dry_run_orphan_inventory(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr("src.core.jobs.integrity.MEDIA_DIR", tmp_path)
    resp = await api_client.post(
        "/admin/cleanup-invalid-tracks?dry_run=true", headers=get_headers(),
    )
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["deleted"] == 0
    assert body["dry_run"] is True
    assert body["requeued"] == 0
    assert body["errors"] == 0


async def test_orphan_cleanup_allows_guarded_non_dry_run(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr("src.core.jobs.integrity.MEDIA_DIR", tmp_path)
    resp = await api_client.post(
        "/admin/cleanup-orphans?dry_run=false", headers=get_headers(),
    )
    assert resp.status_code == 200
    assert resp.json()["deleted"] == 0

@pytest.mark.integration
async def test_artwork_report(api_client: AsyncClient) -> None:
    resp = await api_client.get("/api/artwork-report", headers=get_headers())
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    assert resp.json()["summary"] == {"artwork_health": "healthy"}


async def test_artwork_report_uses_live_track_metadata(api_client: AsyncClient) -> None:
    from src.db import get_session

    with get_session() as session:
        session.add_all([
            Track(spotify_uri="spotify:track:art-one", spotify_id="art-one", title="One", artist="Artist", album="Album", cover_art_url="https://example.test/cover.jpg"),
            Track(spotify_uri="spotify:track:art-two", spotify_id="art-two", title="Two", artist="Artist", album="Album"),
        ])
    response = await api_client.get("/api/artwork-report", headers=get_headers())
    report = response.json()
    assert report["database"] == {
        "total_tracks": 2, "with_cover_art": 1, "missing_cover_art": 1, "coverage_percentage": 50.0,
    }
    assert report["summary"] == {"artwork_health": "degraded"}
    assert report["missing_by_album"] == [{"album": "Album", "count": 1}]


async def test_orphan_cleanup_respects_dry_run_age_and_missing_reference(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from src.db import get_session

    monkeypatch.setattr("src.core.jobs.integrity.MEDIA_DIR", tmp_path)
    old_orphan = tmp_path / "old.mp3"
    old_orphan.write_bytes(b"old")
    os.utime(old_orphan, (1, 1))
    young_orphan = tmp_path / "young.mp3"
    young_orphan.write_bytes(b"young")
    with get_session() as session:
        session.add(Track(
            spotify_uri="spotify:track:missing-file", spotify_id="missing-file", title="Missing",
            artist="Artist", album="Album", status="downloaded", file_path=str(tmp_path / "gone.mp3"), file_sha256="stale",
        ))

    dry_run = await api_client.post("/admin/cleanup-orphans?dry_run=true", headers=get_headers())
    assert dry_run.json()["deleted"] == 1
    assert dry_run.json()["requeued"] == 1
    assert old_orphan.exists()

    applied = await api_client.post("/admin/cleanup-orphans?dry_run=false", headers=get_headers())
    assert applied.json()["deleted"] == 1
    assert not old_orphan.exists()
    assert young_orphan.exists()
    with get_session() as session:
        track = session.query(Track).filter_by(spotify_id="missing-file").one()
        assert track.status == "pending"
        assert track.file_path is None
        assert track.file_sha256 is None


async def test_validate_invalid_tracks_updates_or_marks_missing(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.db import get_session

    class NotFound(Exception):
        http_status = 404

    class Spotify:
        def track(self, spotify_id: str):
            if spotify_id == "gone":
                raise NotFound()
            return {"artists": [{"name": "Repaired artist"}], "album": {"name": "Repaired album", "id": "album", "images": []}}

    monkeypatch.setattr("src.core.jobs.integrity._spotify_metadata_client", Spotify)
    with get_session() as session:
        session.add_all([
            Track(spotify_uri="spotify:track:repair", spotify_id="repair", title="Repair", artist="", album=""),
            Track(spotify_uri="spotify:track:gone", spotify_id="gone", title="Gone", artist="", album=""),
        ])
    response = await api_client.post("/admin/validate-invalid-tracks", headers=get_headers())
    assert response.json()["summary"] == {"checked": 2, "updated": 1, "marked_not_found": 1, "errors": 0}
    with get_session() as session:
        assert session.query(Track).filter_by(spotify_id="repair").one().artist == "Repaired artist"
        assert session.query(Track).filter_by(spotify_id="gone").one().status == "missing"


async def test_integrity_and_backup_are_tracked_jobs(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src import daemon
    from src.core import tasks

    daemon._manual_jobs.clear()
    monkeypatch.setattr(tasks, "integrity_check", lambda: None)
    monkeypatch.setattr(tasks, "db_backup", lambda: "backup.sql")
    for route in ("/api/musicstream/integrity", "/api/musicstream/backup"):
        response = await api_client.post(route, headers=get_headers())
        payload = response.json()["data"]
        assert payload["status_url"].endswith(payload["job_id"])
    jobs = await api_client.get("/api/musicstream/jobs", headers=get_headers())
    assert {job["kind"] for job in jobs.json()["data"]["items"]} >= {"integrity", "backup"}


async def test_websocket_health_uses_live_database_probe(api_client: AsyncClient) -> None:
    from src.daemon import _health_services

    services = _health_services()
    database = next(service for service in services if service["service"] == "Database")
    scheduler = next(service for service in services if service["service"] == "Scheduler")
    assert database["status"] == "online"
    assert isinstance(database["latency_ms"], float)
    assert scheduler["status"] in {"online", "idle"}

@pytest.mark.integration
async def test_refresh_artwork(api_client: AsyncClient) -> None:
    resp = await api_client.post("/api/artwork-refresh", headers=get_headers())
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    assert resp.json() == {"summary": {"processed": 0, "refreshed": 0, "errors": 0}}


async def test_endpoint_fixture_avoids_external_startup(
    api_client: AsyncClient,
) -> None:
    response = await api_client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": True}


@pytest.mark.parametrize("params", [{"mode": "invalid"}, {"limit": 0}])
async def test_refresh_artwork_rejects_invalid_input(
    api_client: AsyncClient, params: dict[str, str | int],
) -> None:
    response = await api_client.post(
        "/api/artwork-refresh", params=params, headers=get_headers(),
    )
    assert response.status_code == 400


@pytest.mark.parametrize("route", [
    "/api/musicstream/health/timeline?limit=500000",
    "/api/musicstream/tracks?limit=500000",
])
async def test_authenticated_list_limits_are_capped(api_client: AsyncClient, route: str) -> None:
    response = await api_client.get(route, headers=get_headers())
    assert response.status_code == 200


@pytest.mark.parametrize("route", [
    "/health/deep",
    "/api/musicstream/health/timeline",
    "/api/musicstream/stats",
    "/api/musicstream/burn-rate",
    "/api/musicstream/tracks",
    "/api/musicstream/metrics",
    "/api/musicstream/jobs",
    "/api/musicstream/jobs/unknown",
    "/api/musicstream/library",
    "/api/musicstream/auth/status",
    "/api/artwork-report",
])
async def test_data_routes_require_auth(
    api_client: AsyncClient, route: str,
) -> None:
    response = await api_client.get(route)
    assert response.status_code == 401


async def test_deep_health_allows_valid_bearer_token(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src import daemon

    monkeypatch.setattr(
        daemon, "_build_deep_health_payload", lambda: {"status": "ok", "reasons": []},
    )
    response = await api_client.get("/health/deep", headers=get_headers())

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "reasons": []}


async def test_daemon_port_is_loopback_bound_by_default() -> None:
    compose = Path(__file__).resolve().parents[1] / "docker-compose.yml"
    assert '"127.0.0.1:9079:9079"' in compose.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "authorization, status", [(None, 401), ("Bearer wrong", 403), ("invalid", 401)],
)
async def test_mutation_requires_auth(
    api_client: AsyncClient, authorization: str | None, status: int,
) -> None:
    headers = {"Authorization": authorization} if authorization else {}
    response = await api_client.post("/admin/cleanup-invalid-tracks", headers=headers)
    assert response.status_code == status


@pytest.mark.parametrize("route", [
    ("GET", "/health"),
    ("GET", "/api/musicstream/stats"),
    ("GET", "/api/musicstream/burn-rate"),
    ("GET", "/api/musicstream/tracks"),
    ("GET", "/api/musicstream/metrics"),
    ("GET", "/api/musicstream/library"),
    ("POST", "/api/musicstream/tracks/reset-failed"),
    ("POST", "/api/musicstream/tracks/1/block"),
    ("POST", "/api/musicstream/tracks/1/unblock"),
    ("POST", "/api/musicstream/upgrade-pass"),
    ("POST", "/api/musicstream/discover-weekly"),
])
async def test_slow_health_probe_does_not_block_other_routes(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, route: tuple[str, str],
) -> None:
    from src.db import get_session

    entered = Event()
    release = Event()

    @contextmanager
    def slow_session() -> Iterator[Session]:
        if not entered.is_set():
            entered.set()
            release.wait(5)
        with get_session() as session:
            yield session

    monkeypatch.setattr("src.db.get_session", slow_session)
    monkeypatch.setattr(
        "src.discovery.discover_weekly.DiscoverWeekly",
        Mock(return_value=Mock(run=Mock(return_value={}))),
    )
    method, path = route
    blocked_request = asyncio.create_task(
        api_client.request(method, path, headers=get_headers()),
    )
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        response = await api_client.get("/health")
        assert response.status_code == 200
        assert not blocked_request.done(), f"{path} blocked health on the ASGI loop"
    finally:
        release.set()
        await blocked_request


async def test_listenbrainz_history_api_sync_export_delete_and_auth(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.daemon as daemon
    from src.db import get_session
    from src.models import ListenHistoryEvent, ListenHistorySyncRun

    unauthorized = await api_client.get("/api/musicstream/listenbrainz-history")
    assert unauthorized.status_code == 401
    unauthorized = await api_client.post("/api/musicstream/listenbrainz-history/sync")
    assert unauthorized.status_code == 401
    unauthorized = await api_client.delete("/api/musicstream/listenbrainz-history")
    assert unauthorized.status_code == 401

    scheduled: list[tuple[str, tuple[object, ...]]] = []

    def fake_start(kind, func, *args, **kwargs):
        scheduled.append((kind, args))
        return {"job_id": "test-history-job"}

    monkeypatch.setattr(daemon, "_start_background_job", fake_start)
    monkeypatch.setattr(daemon, "_active_listen_history_runs", set())

    now = datetime.now(timezone.utc)
    with get_session() as session:
        session.add(Track(
            spotify_uri="spotify:track:history-isolation",
            title="Unrelated track",
            artist="Artist",
        ))
        for index in range(3):
            session.add(ListenHistoryEvent(
                source_event_key=f"recent-{index}",
                listened_at=now - timedelta(days=index),
                track_name=f"Track {index}",
                artist_name="Artist",
            ))
        session.add(ListenHistoryEvent(
            source_event_key="expired-history",
            listened_at=now - timedelta(days=31),
            track_name="Expired",
            artist_name="Artist",
        ))

    started = await api_client.post(
        "/api/musicstream/listenbrainz-history/sync",
        headers=get_headers(),
    )
    assert started.status_code == 200
    run_id = started.json()["data"]["run_id"]
    assert started.json()["data"]["status"] == "running"
    assert scheduled == [("listenbrainz_history", (run_id,))]

    first_page = await api_client.get(
        "/api/musicstream/listenbrainz-history?limit=2",
        headers=get_headers(),
    )
    assert first_page.status_code == 200
    page_data = first_page.json()["data"]
    assert [item["track_name"] for item in page_data["items"]] == ["Track 0", "Track 1"]
    assert page_data["next_cursor"]
    assert page_data["sync"]["run_id"] == run_id
    assert len(scheduled) == 1

    monkeypatch.setattr(daemon, "_active_listen_history_runs", set())
    resumed = await api_client.post(
        "/api/musicstream/listenbrainz-history/sync",
        headers=get_headers(),
    )
    assert resumed.json()["data"] == {"run_id": run_id, "status": "running"}
    assert len(scheduled) == 2

    second_page = await api_client.get(
        f"/api/musicstream/listenbrainz-history?limit=2&cursor={page_data['next_cursor']}",
        headers=get_headers(),
    )
    assert [item["track_name"] for item in second_page.json()["data"]["items"]] == ["Track 2"]

    invalid_cursor = await api_client.get(
        "/api/musicstream/listenbrainz-history?cursor=invalid",
        headers=get_headers(),
    )
    assert invalid_cursor.status_code == 400
    invalid_export = await api_client.get(
        "/api/musicstream/listenbrainz-history/export?format=xml",
        headers=get_headers(),
    )
    assert invalid_export.status_code == 400

    json_export = await api_client.get(
        "/api/musicstream/listenbrainz-history/export?format=json",
        headers=get_headers(),
    )
    assert json_export.status_code == 200
    assert json_export.headers["content-disposition"].endswith(
        'filename="listenbrainz-history.json"',
    )
    assert len(json_export.json()) == 3

    with get_session() as session:
        session.add(ListenHistoryEvent(
            source_event_key="formula-history",
            listened_at=now,
            track_name="=SUM(A1:A2)",
            artist_name="@artist",
        ))

    csv_export = await api_client.get(
        "/api/musicstream/listenbrainz-history/export?format=csv",
        headers=get_headers(),
    )
    assert csv_export.status_code == 200
    assert "Track 2" in csv_export.text
    assert "'=SUM(A1:A2)" in csv_export.text
    assert "'@artist" in csv_export.text

    deleted = await api_client.delete(
        "/api/musicstream/listenbrainz-history",
        headers=get_headers(),
    )
    assert deleted.json()["data"]["deleted"] == 5
    with get_session() as session:
        assert session.query(ListenHistoryEvent).count() == 0
        assert session.query(ListenHistorySyncRun).count() == 1
        assert session.query(Track).filter_by(spotify_uri="spotify:track:history-isolation").count() == 1


async def test_stats_counts_mixed_statuses_in_one_query(
    api_client: AsyncClient,
) -> None:
    import src.db as db

    statuses = [
        "downloaded", "downloaded", "pending", "failed",
        "failed_validation", "timed_out", "downloading", "not_found",
    ]
    with db.get_session() as session:
        session.add_all([
            Track(spotify_uri=f"test:stats:{index}", title="Test", artist="Test",
                  status=status)
            for index, status in enumerate(statuses)
        ])
    assert db._engine is not None
    query_observer = Mock()
    event.listen(db._engine, "before_cursor_execute", query_observer)
    try:
        response = await api_client.get("/api/musicstream/stats", headers=get_headers())
    finally:
        event.remove(db._engine, "before_cursor_execute", query_observer)

    assert response.status_code == 200
    assert response.json()["data"] == {
        "total_tracks": 8, "downloaded": 2, "pending": 1,
        "failed": 3, "active": 1, "progress_pct": 25.0,
    }
    assert query_observer.call_count == 1, "Dashboard stats must use one DB round trip"


async def test_stats_handles_empty_library(api_client: AsyncClient) -> None:
    response = await api_client.get("/api/musicstream/stats", headers=get_headers())
    assert response.status_code == 200
    assert response.json()["data"] == {
        "total_tracks": 0, "downloaded": 0, "pending": 0,
        "failed": 0, "active": 0, "progress_pct": 0.0,
    }


async def test_metrics_include_retained_attempt_aggregates(api_client: AsyncClient) -> None:
    from src.db import get_session

    with get_session() as session:
        track = Track(
            spotify_uri="test:metrics:aggregate", title="Metric test", artist="Artist",
            status="pending",
        )
        session.add(track)
        session.flush()
        session.add_all([
            DownloadAttemptAggregate(
                method="tier2_ytdlp_ytm", success=True, total_count=4,
            ),
            DownloadAttempt(
                track_id=track.id, attempted_at=datetime.now(timezone.utc),
                method="tier2_ytdlp_ytm", success=False,
            ),
        ])

    response = await api_client.get("/api/musicstream/metrics", headers=get_headers())
    assert response.status_code == 200
    row = next(
        item for item in response.json()["data"]
        if item["method"] == "tier2_ytdlp_ytm"
    )
    assert row["success"] == 4
    assert row["fail"] == 1
    assert row["total"] == 5


async def test_login_page_public_and_glance_redirects(api_client: AsyncClient) -> None:
    login = await api_client.get("/login")
    assert login.status_code == 200
    assert "Daemon login" in login.text
    assert '<html lang="en">' in login.text
    assert '<label for="token">Daemon API token</label>' in login.text
    assert "/auth/spotify/login" in login.text

    glance = await api_client.get("/", follow_redirects=False)
    assert glance.status_code == 303
    assert glance.headers["location"].startswith("/login")


async def test_cookie_login_glance_and_csrf_guard(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.core.tasks.refresh_spotify_token_if_expired",
        lambda *a, **k: {"refreshed": False},
    )
    bad = await api_client.post(
        "/auth/token", data={"token": "wrong", "next": "/"}, follow_redirects=False,
    )
    assert bad.status_code == 303
    assert "error" in bad.headers["location"]

    resp = await api_client.post(
        "/auth/token", data={"token": TEST_TOKEN, "next": "/"}, follow_redirects=False,
    )
    assert resp.status_code == 303
    set_cookie = resp.headers.get("set-cookie", "")
    assert "session=" in set_cookie
    assert "HttpOnly" in set_cookie

    glance = await api_client.get("/")
    assert glance.status_code == 200
    assert "% complete" in glance.text
    assert 'nav aria-label="Primary"' in glance.text
    assert "Collection status" in glance.text
    for view in ("Library", "Health", "Metrics", "Artwork", "History"):
        assert view in glance.text
    for _, actions in OPS:
        for label, route, _ in actions:
            assert label in glance.text
            assert f'data-route="{route}"' in glance.text
    for route in (
        "/api/musicstream/library",
        "/api/musicstream/health/timeline",
        "/api/musicstream/metrics",
        "/api/artwork-report",
        "/api/artwork-refresh",
        "/api/musicstream/listenbrainz-history",
    ):
        assert route in glance.text
    assert 'aria-live="polite"' in glance.text

    blocked = await api_client.post("/api/musicstream/sync")
    assert blocked.status_code == 403

    allowed = await api_client.post(
        "/api/musicstream/sync", headers={"X-Requested-With": "fetch"},
    )
    assert allowed.status_code == 200


@pytest.mark.integration
async def test_route_diagnostics_counts_and_redacts(api_client: AsyncClient) -> None:
    import json

    import src.daemon as daemon

    await api_client.get("/health")
    token_in_query = await api_client.get(f"/api/musicstream/tracks?token={TEST_TOKEN}")
    assert token_in_query.status_code == 401
    await api_client.get("/api/musicstream/metrics")  # unauthenticated -> 401
    # a response cannot count itself: call once, then read the next snapshot
    first = await api_client.get("/api/musicstream/metrics", headers=get_headers())
    assert first.status_code == 200
    resp = await api_client.get("/api/musicstream/metrics", headers=get_headers())
    assert resp.status_code == 200
    routes = resp.json()["meta"]["routes"]
    assert routes["/health"]["ok"] >= 1
    assert routes["/api/musicstream/metrics"]["ok"] >= 1
    assert routes["/api/musicstream/metrics"]["error"] >= 1
    registered = {getattr(r, "path", None) for r in daemon.app.routes}
    assert set(routes) <= registered, "diagnostics must only expose route templates"
    assert TEST_TOKEN not in json.dumps(routes)
