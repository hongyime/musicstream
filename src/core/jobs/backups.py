import os
import subprocess
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Callable, Any

from src.core.config import (
    BACKUP_DIR, BACKUP_RETENTION_DAYS, BACKUP_KEEP_COUNT,
)
from src.process_utils import run_with_timeout, terminate_process_tree

from src.core.jobs._common import _BACKUP_LOCK, _BACKUP_VERIFY_LOCK, _DOWNLOAD_ATTEMPT_PRUNE_LOCK, _EXPECTED_RESTORE_TABLES, logger

def db_backup() -> Optional[str]:
    """Serialize database backups and publish only complete dumps."""
    if not _BACKUP_LOCK.acquire(blocking=False):
        logger.info("Database backup skipped: another backup is already running.")
        return None

    try:
        return _db_backup_locked()
    finally:
        _BACKUP_LOCK.release()


def _db_backup_locked() -> Optional[str]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    unique_id = uuid.uuid4().hex[:8]
    backup_path = BACKUP_DIR / f"musicstream_{timestamp}_{unique_id}.sql.gz"
    temp_path = BACKUP_DIR / f".{backup_path.name}.tmp"

    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        logger.error("DATABASE_URL not set; cannot run pg_dump")
        return None

    import urllib.parse as _urlparse
    _u = _urlparse.urlparse(database_url)
    _pg_env = {**os.environ, "PGPASSWORD": _u.password or ""}
    _pg_cmd = [
        "pg_dump", "-h", _u.hostname or "localhost", "-p", str(_u.port or 5432),
        "-U", _u.username or "musicstream", "-d", _u.path.lstrip("/"),
        # Plain SQL, gzip-compressed by pg_dump itself (client >= 16):
        # ~5x smaller than the raw dumps and restorable with a streamed gunzip.
        "--no-password", "--compress=gzip:6", "--file", str(temp_path),
    ]

    logger.info("Running pg_dump → %s", backup_path)
    try:
        result = run_with_timeout(
            _pg_cmd, env=_pg_env, capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            logger.error("pg_dump failed (exit %d): %s", result.returncode, result.stderr[:500])
            return None
        if not temp_path.is_file() or temp_path.stat().st_size <= 0:
            logger.error("pg_dump reported success but produced no usable dump at %s", temp_path)
            return None
        if not _gzip_intact(temp_path):
            logger.error("pg_dump output at %s is not a complete gzip stream", temp_path)
            return None
        os.replace(temp_path, backup_path)
    except Exception as exc:
        logger.error("pg_dump error: %s", exc, exc_info=True)
        return None
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove incomplete backup %s: %s", temp_path, exc)

    _prune_backups()
    return str(backup_path)


def _gzip_intact(path: Path) -> bool:
    """Equivalent of ``gzip -t``: decompress to EOF without keeping the data."""
    import gzip
    import zlib

    try:
        with gzip.open(path, "rb") as fh:
            while fh.read(1024 * 1024):
                pass
        return True
    except (OSError, EOFError, zlib.error):
        return False


def _backup_files() -> list[Path]:
    """Published dumps, newest first: gzip ``.sql.gz`` and legacy ``.sql``."""
    return sorted(
        (
            f for f in BACKUP_DIR.glob("musicstream_*")
            if f.is_file() and f.name.endswith((".sql", ".sql.gz"))
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _prune_backups() -> None:
    keep_limit = max(1, int(globals().get("BACKUP_KEEP_COUNT", BACKUP_KEEP_COUNT)))
    try:
        backups = _backup_files()
        retention_days = max(
            1, int(globals().get("BACKUP_RETENTION_DAYS", BACKUP_RETENTION_DAYS)),
        )
        today = datetime.now(timezone.utc).date()
        first_retained_day = today - timedelta(days=retention_days - 1)
        daily_backups: dict[date, Path] = {}
        for backup in backups:
            backup_day = datetime.fromtimestamp(
                backup.stat().st_mtime, timezone.utc,
            ).date()
            if first_retained_day <= backup_day <= today:
                daily_backups.setdefault(backup_day, backup)

        verified = sorted(
            (p for p in BACKUP_DIR.glob("musicstream_*.verified") if p.is_file()),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )
        protected = set(daily_backups.values())
        if backups:
            protected.add(backups[0])
        if verified:
            verified_backup = BACKUP_DIR / verified[0].name.removesuffix(".verified")
            if verified_backup in backups:
                protected.add(verified_backup)
        keep = set(protected)
        for backup in backups:
            backup_day = datetime.fromtimestamp(
                backup.stat().st_mtime, timezone.utc,
            ).date()
            if not first_retained_day <= backup_day <= today:
                continue
            if len(keep) >= keep_limit:
                break
            keep.add(backup)
        for backup_file in backups:
            try:
                if backup_file not in keep:
                    backup_file.unlink()
                    backup_file.with_name(backup_file.name + ".verified").unlink(missing_ok=True)
                    logger.info("Pruned expired backup: %s", backup_file)
            except FileNotFoundError:
                continue
    except Exception as exc:
        logger.warning("Backup pruning failed: %s", exc)


def prune_download_attempts() -> int:
    """Aggregate and delete attempt rows older than the configured retention."""
    if not _DOWNLOAD_ATTEMPT_PRUNE_LOCK.acquire(blocking=False):
        logger.info("Download-attempt pruning skipped: another prune is running.")
        return 0

    try:
        from sqlalchemy import func

        from src.core import config
        from src.db import get_session
        from src.models import DownloadAttempt, DownloadAttemptAggregate

        cutoff = datetime.now(timezone.utc) - timedelta(
            days=max(1, int(config.DOWNLOAD_ATTEMPT_RETENTION_DAYS))
        )
        normalized_method = func.coalesce(DownloadAttempt.method, "unknown")
        with get_session() as session:
            old_groups = session.query(
                normalized_method,
                DownloadAttempt.success,
                func.count(DownloadAttempt.id),
            ).filter(
                DownloadAttempt.attempted_at < cutoff,
            ).group_by(
                normalized_method, DownloadAttempt.success,
            ).all()

            for method, success, count in old_groups:
                aggregate = session.query(DownloadAttemptAggregate).filter_by(
                    method=method, success=success,
                ).with_for_update().one_or_none()
                if aggregate is None:
                    session.add(DownloadAttemptAggregate(
                        method=method, success=success, total_count=int(count),
                    ))
                else:
                    aggregate.total_count += int(count)

            deleted = session.query(DownloadAttempt).filter(
                DownloadAttempt.attempted_at < cutoff,
            ).delete(synchronize_session=False)

        logger.info(
            "Download-attempt retention pruned %d rows older than %d days into %d aggregates",
            deleted, max(1, int(config.DOWNLOAD_ATTEMPT_RETENTION_DAYS)), len(old_groups),
        )
        return int(deleted)
    except Exception as exc:
        logger.error("Download-attempt retention pruning failed: %s", exc, exc_info=True)
        return 0
    finally:
        _DOWNLOAD_ATTEMPT_PRUNE_LOCK.release()


def _stream_sql_into_psql(
    dump: Path, command: list[str], env: dict[str, str], timeout: float = 1800,
) -> tuple[int, str]:
    """Feed *dump* (``.sql.gz`` decompressed on the fly, or legacy ``.sql``)
    into psql's stdin in 1 MiB chunks. Never loads the dump into memory and
    never hands psql raw gzip bytes. stdout is discarded and stderr goes to a
    temp file so a chatty restore cannot fill a pipe and deadlock. A timer
    kills psql after *timeout* seconds.
    """
    import gzip
    import shutil
    import tempfile

    opener: Callable[..., Any] = gzip.open if dump.name.endswith(".gz") else open
    with tempfile.TemporaryFile() as err, opener(dump, "rb") as src:
        proc = subprocess.Popen(
            command, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=err,
            start_new_session=os.name == "posix",
        )
        timed_out = threading.Event()

        def terminate() -> None:
            timed_out.set()
            terminate_process_tree(proc)

        watchdog = threading.Timer(timeout, terminate)
        watchdog.start()
        try:
            assert proc.stdin is not None
            try:
                shutil.copyfileobj(src, proc.stdin, 1024 * 1024)
            except BrokenPipeError:
                pass  # psql stopped reading (ON_ERROR_STOP); rc + stderr explain why
            finally:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            returncode = proc.wait()
        finally:
            watchdog.cancel()
            watchdog.join()
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(command, timeout)
        err.seek(0)
        return returncode, err.read().decode("utf-8", "replace")


def verify_backup_restore() -> bool:
    """Check basic restoreability: expected tables and a nonempty tracks table."""
    if not _BACKUP_VERIFY_LOCK.acquire(blocking=False):
        logger.info("Backup restore verification skipped: another verification is running.")
        return False

    scratch_db = f"musicstream_restore_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    created = False
    try:
        backups = _backup_files()
        if not backups:
            logger.error("Backup restore verification failed: no SQL backups found in %s", BACKUP_DIR)
            return False
        latest = backups[0]
        database_url = os.environ.get("DATABASE_URL", "")
        if not database_url:
            logger.error("DATABASE_URL not set; cannot verify backup restore")
            return False

        import urllib.parse as _urlparse
        parsed = _urlparse.urlparse(database_url)
        pg_env = {**os.environ, "PGPASSWORD": parsed.password or ""}
        common = [
            "psql", "-h", parsed.hostname or "localhost", "-p", str(parsed.port or 5432),
            "-U", parsed.username or "musicstream", "-d", "postgres", "--no-password",
            "--set", "ON_ERROR_STOP=1",
        ]

        def run_psql(args: list[str], *, stdin=None) -> subprocess.CompletedProcess:
            return run_with_timeout(
                [*common, *args], env=pg_env, stdin=stdin,
                capture_output=True, text=True, timeout=600,
            )

        create = run_psql(["-c", f"CREATE DATABASE {scratch_db};"])
        if create.returncode != 0:
            logger.error("Could not create restore test database: %s", create.stderr[-1000:])
            return False
        created = True

        restore_rc, restore_err = _stream_sql_into_psql(
            latest,
            [
                "psql", "-q", "-h", parsed.hostname or "localhost", "-p", str(parsed.port or 5432),
                "-U", parsed.username or "musicstream", "-d", scratch_db, "--no-password",
                "--set", "ON_ERROR_STOP=1",
            ],
            pg_env,
        )
        if restore_rc != 0:
            logger.error("Backup restore failed on SQL error: %s", restore_err[-1500:])
            return False

        table_query = (
            "SELECT string_agg(table_name, ',' ORDER BY table_name) "
            "FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'"
        )
        tables_result = run_psql(["-d", scratch_db, "-tAc", table_query])
        if tables_result.returncode != 0:
            logger.error("Could not inspect restored tables: %s", tables_result.stderr[-1000:])
            return False
        restored_tables = set(filter(None, tables_result.stdout.strip().split(",")))
        missing = sorted(set(_EXPECTED_RESTORE_TABLES) - restored_tables)
        if missing:
            logger.error("Backup restore is missing expected tables: %s", ", ".join(missing))
            return False

        count_result = run_psql(["-d", scratch_db, "-tAc", "SELECT count(*) FROM tracks;"])
        if count_result.returncode != 0 or not count_result.stdout.strip().isdigit():
            logger.error("Could not verify restored tracks table: %s", count_result.stderr[-1000:])
            return False
        if int(count_result.stdout.strip()) <= 0:
            logger.error("Backup restore verified schema but tracks table is empty")
            return False

        logger.info(
            "Backup restore verified: %s restored %s tracks and all %d expected tables",
            latest.name, count_result.stdout.strip(), len(_EXPECTED_RESTORE_TABLES),
        )
        marker = latest.with_name(latest.name + ".verified")
        marker.touch(exist_ok=True)
        return True
    except Exception as exc:
        logger.error("Backup restore verification failed: %s", exc, exc_info=True)
        return False
    finally:
        if created:
            try:
                import urllib.parse as _urlparse
                parsed = _urlparse.urlparse(os.environ["DATABASE_URL"])
                pg_env = {**os.environ, "PGPASSWORD": parsed.password or ""}
                cleanup = run_with_timeout(
                    [
                        "psql", "-h", parsed.hostname or "localhost", "-p", str(parsed.port or 5432),
                        "-U", parsed.username or "musicstream", "-d", "postgres", "--no-password",
                        "--set", "ON_ERROR_STOP=1", "-c", f"DROP DATABASE IF EXISTS {scratch_db};",
                    ],
                    env=pg_env, capture_output=True, text=True, timeout=120,
                )
                if cleanup.returncode != 0:
                    logger.error("Could not drop restore test database %s: %s", scratch_db, cleanup.stderr[-1000:])
            except Exception as exc:
                logger.error("Could not clean restore test database %s: %s", scratch_db, exc)
        _BACKUP_VERIFY_LOCK.release()

# ── Wrapper Tasks ─────────────────────────────────────────────────────────────
