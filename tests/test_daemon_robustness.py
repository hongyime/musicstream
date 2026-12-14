from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture()
def daemon_module(monkeypatch):
    import src.daemon as daemon

    daemon._manual_jobs.clear()
    yield daemon
    daemon._manual_jobs.clear()


@pytest.mark.asyncio
async def test_spotify_callback_persists_new_cache(daemon_module, monkeypatch, tmp_path):
    cache_path = tmp_path / "spotify_token.json"
    cached = {"access_token": "new-token", "refresh_token": "new-refresh", "expires_at": 12345}

    class AuthManager:
        def get_access_token(self, *, code, check_cache):
            assert (code, check_cache) == ("oauth-code", False)
            return "new-token"

        def get_cached_token(self):
            return cached

    monkeypatch.setattr(daemon_module, "SPOTIFY_TOKEN_CACHE", str(cache_path))
    monkeypatch.setattr(daemon_module, "_get_auth_manager", lambda: AuthManager())
    monkeypatch.setattr("src.ingestion.scraper.clear_spotify_api_auth_failure", lambda: None)

    response = await daemon_module.spotify_callback(code="oauth-code")

    assert response.headers["location"] == "/?auth=ok"
    assert json.loads(cache_path.read_text()) == cached
    assert cache_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_background_job_reports_completion(daemon_module):
    job = daemon_module._start_background_job("unit", lambda: {"ok": True})
    record = daemon_module._manual_jobs[job["job_id"]]

    await asyncio.wait_for(record["task"], timeout=2)
    view = daemon_module._job_view(record)

    assert job["status"] == "queued"
    assert view["status"] == "completed"
    assert view["result"] == {"ok": True}
    assert view["error"] is None
    assert view["started_at"] is not None
    assert view["completed_at"] is not None


@pytest.mark.asyncio
async def test_background_job_reports_failure(daemon_module):
    def broken():
        raise RuntimeError("boom")

    job = daemon_module._start_background_job("unit", broken)
    record = daemon_module._manual_jobs[job["job_id"]]

    await asyncio.wait_for(record["task"], timeout=2)
    view = daemon_module._job_view(record)

    assert view["status"] == "failed"
    assert "RuntimeError: boom" in view["error"]


@pytest.mark.asyncio
async def test_manual_spotify_sync_returns_job_without_waiting(daemon_module, monkeypatch):
    ran = []

    def fake_sync():
        ran.append(True)

    monkeypatch.setattr(daemon_module.tasks, "spotify_incremental_sync", fake_sync)

    response = await daemon_module.trigger_sync()
    job_id = response.data["job_id"]
    record = daemon_module._manual_jobs[job_id]

    assert response.data["queued"] is True
    assert response.data["status_url"] == f"/api/musicstream/jobs/{job_id}"
    await asyncio.wait_for(record["task"], timeout=2)
    assert ran == [True]


@pytest.mark.asyncio
async def test_lb_discovery_self_heal_loop_calls_check_hourly(daemon_module, monkeypatch):
    checks = []

    async def sleep_then_cancel(seconds):
        assert seconds == 3600
        if checks:
            raise asyncio.CancelledError

    monkeypatch.setattr(daemon_module.asyncio, "sleep", sleep_then_cancel)
    monkeypatch.setattr(
        daemon_module,
        "_self_heal_lb_discovery_if_overdue",
        lambda: checks.append("checked"),
    )

    with pytest.raises(asyncio.CancelledError):
        await daemon_module._lb_discovery_self_heal_loop()

    assert checks == ["checked"]


@pytest.mark.asyncio
async def test_lb_discovery_self_heal_dispatches_overdue_run(daemon_module, monkeypatch):
    dispatched = Event()
    monkeypatch.setattr(daemon_module, "_lb_discovery_overdue", lambda: True)
    monkeypatch.setattr(daemon_module.tasks, "listenbrainz_discovery", dispatched.set)

    daemon_module._self_heal_lb_discovery_if_overdue()

    assert await asyncio.to_thread(dispatched.wait, 2)


def test_write_health_snapshot_creates_timeline_and_latest(daemon_module, tmp_path, monkeypatch):
    timeline = tmp_path / "health_snapshots.jsonl"
    latest = tmp_path / "health_latest.json"
    monkeypatch.setenv("HEALTH_SNAPSHOT_PATH", str(timeline))
    monkeypatch.setenv("HEALTH_LATEST_PATH", str(latest))

    daemon_module._write_health_snapshot({"status": "ok", "db": True})

    rows = timeline.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    payload = json.loads(rows[0])
    assert payload["status"] == "ok"
    assert payload["db"] is True
    assert payload["manual_jobs"] == {"total": 0, "active": 0}
    assert json.loads(latest.read_text(encoding="utf-8"))["snapshot_at"] == payload["snapshot_at"]


@pytest.mark.asyncio
async def test_spa_does_not_serve_paths_outside_static(daemon_module, tmp_path, monkeypatch):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    index = static_dir / "index.html"
    index.write_text("dashboard", encoding="utf-8")
    secret = tmp_path / ".env"
    secret.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(daemon_module, "static_path", static_dir)

    response = await daemon_module.serve_spa("../.env")

    assert response.path == index


@pytest.mark.asyncio
async def test_health_broadcast_skips_database_probe_without_connections(daemon_module, monkeypatch):
    calls = []

    async def fake_to_thread(func, *args):
        calls.append(func)
        return []

    async def cancel_after_sleep(seconds):
        assert seconds == 5
        raise asyncio.CancelledError

    monkeypatch.setattr(daemon_module.manager, "active_connections", [])
    monkeypatch.setattr(daemon_module.asyncio, "to_thread", fake_to_thread)
    monkeypatch.setattr(daemon_module.asyncio, "sleep", cancel_after_sleep)

    with pytest.raises(asyncio.CancelledError):
        await daemon_module._broadcast_health()

    assert calls == []


def test_build_deep_health_payload_degrades_on_stale_download_progress(daemon_module, monkeypatch):
    now = datetime.now(timezone.utc)

    class _Query:
        def scalar(self):
            return now

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, statement):
            return None

        def query(self, *args):
            return _Query()

    monkeypatch.setattr(daemon_module, "scheduler", SimpleNamespace(running=True))
    monkeypatch.setattr("src.db.get_session", lambda: _Session())
    monkeypatch.setattr(
        daemon_module.tasks,
        "get_download_liveness",
        lambda daemon_uptime_seconds: {
            "pending": 10,
            "downloading": 0,
            "stale_downloading": 0,
            "progress_fresh": False,
        },
    )
    monkeypatch.setattr(
        "src.ingestion.spotify_auth.token_freshness",
        lambda: {"present": True, "hours_left": 1.0},
    )

    payload = daemon_module._build_deep_health_payload()

    assert payload["status"] == "degraded"
    assert "download-progress-stale" in payload["reasons"]
    assert payload["download_liveness"]["progress_fresh"] is False


def test_build_deep_health_payload_reports_media_and_spotify_auth_failures(
    daemon_module, monkeypatch, tmp_path,
):
    now = datetime.now(timezone.utc)

    class _Query:
        def scalar(self):
            return now

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, statement):
            return None

        def query(self, *args):
            return _Query()

    monkeypatch.setattr(daemon_module, "scheduler", SimpleNamespace(running=True))
    monkeypatch.setattr("src.db.get_session", lambda: _Session())
    monkeypatch.setattr(
        daemon_module.tasks,
        "get_download_liveness",
        lambda daemon_uptime_seconds: {
            "pending": 0,
            "downloading": 0,
            "stale_downloading": 0,
            "progress_fresh": True,
        },
    )
    monkeypatch.setattr(
        "src.ingestion.spotify_auth.token_freshness",
        lambda: {"present": True, "hours_left": 1.0},
    )
    monkeypatch.setattr(daemon_module, "MEDIA_DIR", tmp_path)
    monkeypatch.setattr("src.ingestion.scraper.spotify_api_auth_failed", lambda: True)

    payload = daemon_module._build_deep_health_payload()

    assert payload["media_ready"] is False
    assert payload["spotify_api_auth_failed"] is True
    assert "media-not-ready" in payload["reasons"]
    assert "spotify-api-auth-failed" in payload["reasons"]


def test_download_progress_alerts_after_two_stale_checks(daemon_module, monkeypatch, tmp_path):
    tasks = daemon_module.tasks
    state_path = tmp_path / "download_progress_alert_state.json"
    monkeypatch.setattr("src.core.jobs.pipeline._download_progress_alert_state_path", lambda: state_path)
    monkeypatch.setattr(
        "src.core.jobs.pipeline.get_download_liveness",
        lambda **_kwargs: {
            "downloads_disabled": False,
            "pending": 25,
            "eligible_pending": 25,
            "past_startup_grace": True,
            "progress_fresh": False,
            "last_success_age_seconds": 25_000,
        },
    )
    notify = MagicMock(return_value=True)
    monkeypatch.setattr("src.services.notify.notify_failure", notify)

    tasks.monitor_download_progress(daemon_uptime_seconds=3600)
    notify.assert_not_called()
    assert json.loads(state_path.read_text())["stale_checks"] == 1

    tasks.monitor_download_progress(daemon_uptime_seconds=4500)
    notify.assert_called_once()
    assert "25 eligible pending" in notify.call_args.kwargs["detail"]

    tasks.monitor_download_progress(daemon_uptime_seconds=5400)
    notify.assert_called_once()


@pytest.mark.parametrize(
    "liveness",
    [
        {
            "downloads_disabled": False,
            "pending": 0,
            "eligible_pending": 0,
            "past_startup_grace": True,
            "progress_fresh": False,
        },
        {
            "downloads_disabled": True,
            "pending": 25,
            "eligible_pending": 25,
            "past_startup_grace": True,
            "progress_fresh": False,
        },
        {
            "downloads_disabled": False,
            "pending": 25,
            "eligible_pending": 25,
            "past_startup_grace": False,
            "progress_fresh": False,
        },
        {
            "downloads_disabled": False,
            "pending": 25,
            "eligible_pending": 0,
            "past_startup_grace": True,
            "progress_fresh": False,
        },
    ],
)
def test_download_progress_monitor_ignores_ineligible_queue(
    daemon_module, monkeypatch, tmp_path, liveness,
):
    tasks = daemon_module.tasks
    state_path = tmp_path / "download_progress_alert_state.json"
    state_path.write_text(json.dumps({"stale_checks": 1, "alerted": False}))
    monkeypatch.setattr("src.core.jobs.pipeline._download_progress_alert_state_path", lambda: state_path)
    monkeypatch.setattr("src.core.jobs.pipeline.get_download_liveness", lambda **_kwargs: liveness)
    notify = MagicMock()
    monkeypatch.setattr("src.services.notify.notify_failure", notify)

    tasks.monitor_download_progress(daemon_uptime_seconds=3600)

    notify.assert_not_called()
    assert json.loads(state_path.read_text())["stale_checks"] == 0


def test_download_progress_monitor_is_scheduled(daemon_module, monkeypatch):
    scheduler = MagicMock()
    monkeypatch.setattr(daemon_module, "scheduler", scheduler)

    daemon_module._register_scheduler_jobs()

    call = next(
        call for call in scheduler.add_job.call_args_list
        if call.kwargs.get("id") == "download_progress_monitor"
    )
    assert call.args[0] is daemon_module._monitor_download_progress
    assert call.args[1] == "interval"
    assert call.kwargs["minutes"] == 15
