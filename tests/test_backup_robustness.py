from __future__ import annotations

import os
import gzip
import subprocess
import time
from datetime import datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import src.core.tasks as tasks


def test_backup_publishes_only_complete_unique_dump(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups._prune_backups", lambda: None)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")

    def fake_run(command, **kwargs):
        import gzip
        dump_path = Path(command[command.index("--file") + 1])
        assert dump_path.suffix == ".tmp"
        dump_path.write_bytes(gzip.compress(b"-- complete dump"))
        return MagicMock(returncode=0, stderr="")

    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", fake_run)
    result = tasks.db_backup()

    assert result is not None
    published = Path(result)
    assert published.is_file()
    import gzip
    assert gzip.decompress(published.read_bytes()) == b"-- complete dump"
    assert not list(tmp_path.glob("*.tmp"))
    assert not list(tmp_path.glob(".*.tmp"))


def test_backup_failure_removes_partial_dump_and_never_publishes(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")

    def fake_run(command, **kwargs):
        Path(command[command.index("--file") + 1]).write_text("partial", encoding="utf-8")
        return MagicMock(returncode=1, stderr="dump failed")

    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", fake_run)
    assert tasks.db_backup() is None
    assert list(tmp_path.iterdir()) == []


def test_backup_timeout_removes_partial_dump_and_releases_lock(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")

    def timeout(command, **kwargs):
        Path(command[command.index("--file") + 1]).write_text("partial", encoding="utf-8")
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", timeout)
    assert tasks.db_backup() is None
    assert list(tmp_path.iterdir()) == []
    assert tasks._BACKUP_LOCK.acquire(blocking=False)
    tasks._BACKUP_LOCK.release()


def test_backup_lock_skips_overlapping_invocation(monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", lambda *args, **kwargs: pytest.fail("pg_dump must not run"))
    tasks._BACKUP_LOCK.acquire()
    try:
        assert tasks.db_backup() is None
    finally:
        tasks._BACKUP_LOCK.release()


def test_backup_retention_uses_age_not_file_count(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_RETENTION_DAYS", 14)
    now = time.time()
    old = tmp_path / "musicstream_old.sql"
    recent = tmp_path / "musicstream_recent.sql"
    old.write_text("old", encoding="utf-8")
    recent.write_text("recent", encoding="utf-8")
    os.utime(old, (now - 15 * 86400, now - 15 * 86400))
    os.utime(recent, (now - 13 * 86400, now - 13 * 86400))

    tasks._prune_backups()

    assert not old.exists()
    assert recent.exists()


def test_backup_retention_enforces_keep_count(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_RETENTION_DAYS", 14)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_KEEP_COUNT", 2)
    now = time.time()
    b1 = tmp_path / "musicstream_1.sql"
    b2 = tmp_path / "musicstream_2.sql"
    b3 = tmp_path / "musicstream_3.sql"
    b1.write_text("b1", encoding="utf-8")
    b2.write_text("b2", encoding="utf-8")
    b3.write_text("b3", encoding="utf-8")
    os.utime(b1, (now - 100, now - 100))
    os.utime(b2, (now - 200, now - 200))
    os.utime(b3, (now - 300, now - 300))

    tasks._prune_backups()

    assert b1.exists()
    assert b2.exists()
    assert not b3.exists()


def test_backup_retention_never_prunes_only_remaining_backup_on_age(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_RETENTION_DAYS", 2)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_KEEP_COUNT", 2)
    now = time.time()
    only_backup = tmp_path / "musicstream_only.sql"
    only_backup.write_text("only", encoding="utf-8")
    os.utime(only_backup, (now - 30 * 86400, now - 30 * 86400))

    tasks._prune_backups()

    assert only_backup.exists()


def test_backup_retention_preserves_latest_and_verified_and_removes_pruned_marker(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_RETENTION_DAYS", 1)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_KEEP_COUNT", 2)
    now = time.time()
    old_verified = tmp_path / "musicstream_verified.sql"
    latest = tmp_path / "musicstream_latest.sql"
    middle = tmp_path / "musicstream_middle.sql"
    for path, age in ((old_verified, 5), (latest, 0), (middle, 2)):
        path.write_text("dump", encoding="utf-8")
        os.utime(path, (now - age * 86400, now - age * 86400))
    marker = tmp_path / (old_verified.name + ".verified")
    marker.touch()
    pruned_marker = tmp_path / (middle.name + ".verified")
    pruned_marker.touch()
    os.utime(pruned_marker, (now - 2 * 86400, now - 2 * 86400))

    tasks._prune_backups()

    assert old_verified.exists() and latest.exists()
    assert not middle.exists()
    assert not pruned_marker.exists()


def test_backup_retention_keeps_daily_restore_points_beyond_count_limit(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_RETENTION_DAYS", 14)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_KEEP_COUNT", 1)

    today = datetime.now(timezone.utc).date()
    daily_backups: dict[int, Path] = {}
    for age_days in range(15):
        backup = tmp_path / f"musicstream_day_{age_days}.sql.gz"
        backup.write_bytes(gzip.compress(b"-- complete backup"))
        stamp = datetime.combine(
            today - timedelta(days=age_days),
            datetime_time(hour=12),
            tzinfo=timezone.utc,
        ).timestamp()
        os.utime(backup, (stamp, stamp))
        daily_backups[age_days] = backup

    same_day_extra = tmp_path / "musicstream_today_extra.sql.gz"
    same_day_extra.write_bytes(gzip.compress(b"-- extra startup backup"))
    today_extra_stamp = datetime.combine(
        today, datetime_time(hour=10), tzinfo=timezone.utc,
    ).timestamp()
    os.utime(same_day_extra, (today_extra_stamp, today_extra_stamp))

    verified = tmp_path / "musicstream_old_verified.sql.gz"
    verified.write_bytes(gzip.compress(b"-- restore-verified backup"))
    verified_stamp = datetime.combine(
        today - timedelta(days=30),
        datetime_time(hour=12),
        tzinfo=timezone.utc,
    ).timestamp()
    os.utime(verified, (verified_stamp, verified_stamp))
    (tmp_path / f"{verified.name}.verified").touch()

    tasks._prune_backups()

    assert all(daily_backups[age].exists() for age in range(14))
    assert not daily_backups[14].exists()
    assert not same_day_extra.exists()
    assert verified.exists()


def test_restore_verification_stops_on_restore_error_and_cleans_database(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")
    dump = tmp_path / "musicstream_test.sql"
    dump.write_text("-- dump", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return MagicMock(returncode=0, stderr="", stdout="")

    class _FailingPsql(_FakePsql):
        def __init__(self, command, **kwargs):
            super().__init__(command, **kwargs)
            assert "ON_ERROR_STOP=1" in command
            self.returncode = 1

    _FakePsql.instances = []
    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", fake_run)
    monkeypatch.setattr("subprocess.Popen", _FailingPsql)
    assert tasks.verify_backup_restore() is False
    assert len(_FakePsql.instances) == 1
    assert not (dump.with_name(dump.name + ".verified")).exists()
    assert any("DROP DATABASE IF EXISTS" in command for args in calls for command in args)


def test_restore_verification_checks_all_tables_and_track_data(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")
    (tmp_path / "musicstream_test.sql").write_text("-- dump", encoding="utf-8")

    def fake_run(command, **kwargs):
        if "-c" in command and command[command.index("-c") + 1].startswith("CREATE DATABASE"):
            return MagicMock(returncode=0, stderr="", stdout="")
        query = command[-1]
        if "information_schema.tables" in query:
            return MagicMock(
                returncode=0,
                stderr="",
                stdout=",".join(tasks._EXPECTED_RESTORE_TABLES),
            )
        if query == "SELECT count(*) FROM tracks;":
            return MagicMock(returncode=0, stderr="", stdout="12\n")
        return MagicMock(returncode=0, stderr="", stdout="")

    _FakePsql.instances = []
    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePsql)
    assert tasks.verify_backup_restore() is True
    assert _FakePsql.instances[0].stdin.getvalue() == b"-- dump", "legacy .sql streams as-is"
    assert (tmp_path / "musicstream_test.sql.verified").exists()


def test_monthly_restore_verification_is_scheduled():
    import src.daemon as daemon

    scheduler = MagicMock()
    original = daemon.scheduler
    daemon.scheduler = scheduler
    try:
        daemon._register_scheduler_jobs()
    finally:
        daemon.scheduler = original

    call = next(call for call in scheduler.add_job.call_args_list if call.kwargs.get("id") == "backup_restore_verify")
    assert call.args[0] is tasks.verify_backup_restore
    assert call.args[1] == "cron"
    assert call.kwargs["day"] == 1
    assert call.kwargs["hour"] == 6


def test_orphan_inventory_job_uses_configured_week_interval(monkeypatch):
    import src.daemon as daemon

    scheduler = MagicMock()
    monkeypatch.setattr(daemon, "scheduler", scheduler)
    monkeypatch.setattr("src.core.scheduler.ORPHAN_INVENTORY_INTERVAL_DAYS", 3)

    daemon._register_scheduler_jobs()

    call = next(
        call for call in scheduler.add_job.call_args_list
        if call.kwargs.get("id") == "orphan_file_inventory"
    )
    assert call.args[0] is tasks.log_orphan_file_inventory
    assert call.args[1] == "interval"
    assert call.kwargs["days"] == 3


# ── C2: gzip-compressed dumps ─────────────────────────────────────────────────

SQL = "-- PostgreSQL database dump\nCREATE TABLE tracks (id int);\n" + ("INSERT INTO tracks VALUES (1);\n" * 2000)


def test_backup_writes_gzip_dump_with_pg_dump_compression(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups._prune_backups", lambda: None)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")
    seen: list[list[str]] = []

    def fake_run(command, **kwargs):
        seen.append(command)
        assert "--compress=gzip:6" in command
        out = Path(command[command.index("--file") + 1])
        with gzip.open(out, "wt", encoding="utf-8") as fh:
            fh.write(SQL)
        return MagicMock(returncode=0, stderr="")

    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", fake_run)
    published = Path(tasks.db_backup())

    assert published.name.endswith(".sql.gz")
    with gzip.open(published, "rt", encoding="utf-8") as fh:
        assert fh.read() == SQL
    assert published.stat().st_size < 0.3 * len(SQL.encode())
    assert not list(tmp_path.glob(".*.tmp"))


def test_backup_rejects_corrupt_gzip_output(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups._prune_backups", lambda: None)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")

    def fake_run(command, **kwargs):
        out = Path(command[command.index("--file") + 1])
        good = gzip.compress(SQL.encode())
        out.write_bytes(good[: len(good) // 2])  # truncated stream
        return MagicMock(returncode=0, stderr="")

    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", fake_run)
    assert tasks.db_backup() is None
    assert list(tmp_path.iterdir()) == []


def test_prune_handles_gzip_legacy_sql_and_verified_markers(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_RETENTION_DAYS", 1)
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_KEEP_COUNT", 2)
    now = time.time()
    verified_legacy = tmp_path / "musicstream_a.sql"
    newest_gz = tmp_path / "musicstream_c.sql.gz"
    middle_gz = tmp_path / "musicstream_b.sql.gz"
    for path, age in ((verified_legacy, 5), (middle_gz, 2), (newest_gz, 0)):
        path.write_bytes(b"x")
        os.utime(path, (now - age * 86400, now - age * 86400))
    (tmp_path / (verified_legacy.name + ".verified")).touch()
    middle_marker = tmp_path / (middle_gz.name + ".verified")
    middle_marker.touch()
    os.utime(middle_marker, (now - 3 * 86400, now - 3 * 86400))

    tasks._prune_backups()

    assert newest_gz.exists() and verified_legacy.exists()
    assert not middle_gz.exists() and not middle_marker.exists()


class _FakePsql:
    """Popen stand-in recording the bytes psql receives on stdin."""

    instances: list["_FakePsql"] = []

    def __init__(self, command, **kwargs):
        import io
        self.command = command
        self.kwargs = kwargs
        self.stdin = io.BytesIO()
        self.stdin.close = lambda: None  # keep buffer readable after close()
        self.returncode = 0
        _FakePsql.instances.append(self)

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


def test_restore_verification_streams_decompressed_sql_into_psql(tmp_path, monkeypatch):
    monkeypatch.setattr("src.core.jobs.backups.BACKUP_DIR", tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db/musicstream")
    dump = tmp_path / "musicstream_test.sql.gz"
    dump.write_bytes(gzip.compress(SQL.encode()))
    _FakePsql.instances = []

    def fake_run(command, **kwargs):
        assert kwargs.get("stdin") is None, "restore must stream through Popen"
        query = command[-1]
        if "information_schema.tables" in query:
            return MagicMock(returncode=0, stderr="", stdout=",".join(tasks._EXPECTED_RESTORE_TABLES))
        if query == "SELECT count(*) FROM tracks;":
            return MagicMock(returncode=0, stderr="", stdout="2000\n")
        return MagicMock(returncode=0, stderr="", stdout="")

    monkeypatch.setattr("src.core.jobs.backups.run_with_timeout", fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePsql)

    assert tasks.verify_backup_restore() is True
    (psql,) = _FakePsql.instances
    assert "ON_ERROR_STOP=1" in psql.command
    assert psql.stdin.getvalue() == SQL.encode(), "psql must receive plain SQL, not gzip bytes"
    assert (tmp_path / "musicstream_test.sql.gz.verified").exists()


def test_stream_restore_times_out_and_terminates_process(tmp_path):
    import subprocess
    import sys

    dump = tmp_path / "musicstream_test.sql"
    dump.write_text("-- dump", encoding="utf-8")

    with pytest.raises(subprocess.TimeoutExpired):
        tasks._stream_sql_into_psql(
            dump,
            [sys.executable, "-c", "import time; time.sleep(30)"],
            os.environ.copy(),
            timeout=0.1,
        )


# ── C2: honest yt-dlp drift check (no in-container pip) ───────────────────────
def test_update_ytdlp_checks_pypi_drift_without_pip(monkeypatch, caplog):
    import logging
    import yt_dlp.version

    monkeypatch.setattr("subprocess.run",
                        lambda *a, **k: pytest.fail("update_ytdlp must not run pip"))
    monkeypatch.setattr(yt_dlp.version, "__version__", "2026.11.23")

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"info": {"version": "2026.12.01"}}

    calls = []

    def fake_get(url, timeout=None, **kwargs):
        calls.append(url)
        return _Resp()

    import requests
    monkeypatch.setattr(requests, "get", fake_get)

    with caplog.at_level(logging.WARNING):
        report = tasks.update_ytdlp()

    assert calls == ["https://pypi.org/pypi/yt-dlp/json"]
    assert report == {"installed": "2026.11.23", "latest": "2026.12.01", "drift": True, "probe_ok": True, "tier_success_rate_24h": None}
    assert any("rebuild" in r.getMessage().lower() for r in caplog.records)


def test_update_ytdlp_reports_no_drift_when_current(monkeypatch):
    import requests
    import yt_dlp.version

    monkeypatch.setattr(yt_dlp.version, "__version__", "2026.12.01")
    monkeypatch.setattr(requests, "get", lambda url, timeout=None, **k: MagicMock(
        status_code=200, raise_for_status=lambda: None,
        json=lambda: {"info": {"version": "2026.12.01"}}))

    assert tasks.update_ytdlp() == {"installed": "2026.12.01", "latest": "2026.12.01", "drift": False, "probe_ok": True, "tier_success_rate_24h": None}
