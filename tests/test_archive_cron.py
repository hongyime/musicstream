"""Daily archive-manifest cron: bounded resume + flock skip (no concurrency)."""
from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path

import pytest

from src.core.jobs import ops


@pytest.fixture()
def fake_session(monkeypatch: pytest.MonkeyPatch):
    @contextmanager
    def _get_session():
        yield object()

    monkeypatch.setattr("src.db.get_session", _get_session)


def test_scheduled_archive_resumes_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_session,
) -> None:
    calls = []

    def fake_run(session, output, media_root, **kwargs):
        calls.append((output, media_root, kwargs))
        return {"entries": 123, "processed": 10}

    monkeypatch.setattr("src.scripts.archive_manifest.run_manifest", fake_run)
    (tmp_path / "archive-manifest.jsonl.partial").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("ARCHIVE_MANIFEST_PATH", str(tmp_path / "archive-manifest.jsonl"))
    monkeypatch.delenv("ARCHIVE_MANIFEST_MAX_SECONDS", raising=False)

    result = ops.archive_manifest_scheduled()

    assert result == {"entries": 123, "processed": 10}
    [(output, media_root, kwargs)] = calls
    assert output == tmp_path / "archive-manifest.jsonl"
    assert kwargs["resume"] is True
    assert kwargs["max_seconds"] == 600.0
    assert str(media_root)


def test_scheduled_archive_skips_when_locked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_session,
) -> None:
    called = []
    monkeypatch.setattr(
        "src.scripts.archive_manifest.run_manifest",
        lambda *a, **k: called.append(True),
    )
    monkeypatch.setenv("ARCHIVE_MANIFEST_PATH", str(tmp_path / "archive-manifest.jsonl"))
    (tmp_path / "archive-manifest.jsonl.partial").write_text("{}\n", encoding="utf-8")
    lock_path = tmp_path / "archive-manifest.jsonl.lock"
    holder = lock_path.open("a")
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert ops.archive_manifest_scheduled() is None
    finally:
        holder.close()
    assert called == []


def test_scheduled_archive_skips_without_partial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_session,
) -> None:
    called = []
    monkeypatch.setattr(
        "src.scripts.archive_manifest.run_manifest",
        lambda *a, **k: called.append(True),
    )
    monkeypatch.setenv("ARCHIVE_MANIFEST_PATH", str(tmp_path / "archive-manifest.jsonl"))
    assert ops.archive_manifest_scheduled() is None
    assert called == []
