"""T8 canary: drift/probe/degradation alerts from jobs.ops.update_ytdlp."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.core.jobs import ops


def _fake_pypi(version: str):
    resp = MagicMock()
    resp.json.return_value = {"info": {"version": version}}
    resp.raise_for_status.return_value = None
    return resp


@pytest.fixture()
def captured(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "src.services.notify.notify_failure",
        lambda title, detail="": calls.append((title, detail)),
    )
    monkeypatch.setattr(ops, "_tier_success_rate_24h", lambda: None)
    return calls


def test_drift_notifies_and_reports(monkeypatch: pytest.MonkeyPatch, captured):
    import yt_dlp.version

    installed = str(yt_dlp.version.__version__)
    monkeypatch.setattr("requests.get", lambda url, timeout: _fake_pypi("2999.1.1"))
    result = ops.update_ytdlp()
    assert result is not None
    assert result["installed"] == installed
    assert result["drift"] is True
    assert result["probe_ok"] is True
    assert [t for t, _ in captured] == ["yt-dlp drift"]


def test_no_drift_no_notify(monkeypatch: pytest.MonkeyPatch, captured):
    import yt_dlp.version

    installed = str(yt_dlp.version.__version__)
    monkeypatch.setattr("requests.get", lambda url, timeout: _fake_pypi(installed))
    result = ops.update_ytdlp()
    assert result is not None
    assert result["drift"] is False
    assert captured == []


def test_probe_failure_notifies(monkeypatch: pytest.MonkeyPatch, captured):
    import yt_dlp.version

    installed = str(yt_dlp.version.__version__)
    monkeypatch.setattr("requests.get", lambda url, timeout: _fake_pypi(installed))
    monkeypatch.setattr(ops, "_probe_ytdlp", lambda: False)
    result = ops.update_ytdlp()
    assert result is not None
    assert result["probe_ok"] is False
    assert [t for t, _ in captured] == ["yt-dlp probe failed"]


def test_degraded_tier_rate_notifies(monkeypatch: pytest.MonkeyPatch, captured):
    import yt_dlp.version

    installed = str(yt_dlp.version.__version__)
    monkeypatch.setattr("requests.get", lambda url, timeout: _fake_pypi(installed))
    monkeypatch.setattr(ops, "_tier_success_rate_24h", lambda: 0.3)
    result = ops.update_ytdlp()
    assert result is not None
    assert result["tier_success_rate_24h"] == 0.3
    assert [t for t, _ in captured] == ["yt-dlp tiers degraded"]
    assert "roll back" in captured[0][1]
