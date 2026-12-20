"""
musicstream/daemon.py — FastAPI + APScheduler Control Plane
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import logging.handlers
import os
import secrets as _secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, Request, HTTPException, WebSocket, WebSocketDisconnect, Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from apscheduler.schedulers.background import BackgroundScheduler
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth, SpotifyPKCE

from src.core.scheduler import (
    SCHEDULER_ADVISORY_LOCK_KEY,
    STARTUP_ADVISORY_LOCK_KEY,
    advisory_lock_is_held,
    register_jobs,
    try_acquire_advisory_lock,
)
from src.schemas.responses import ApiResponse, TrackStats
from src.rate_limiter import get_adaptive_provider_limiter
from src.ws.manager import manager
from src.core.config import (
    LOG_DIR, TIMEZONE, SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET,
    SPOTIFY_TOKEN_CACHE, SPOTIFY_HTTP_TIMEOUT_SECONDS, DAEMON_API_TOKEN,
    MEDIA_DIR,
)
import src.core.tasks as tasks

# ── Logging Setup ─────────────────────────────────────────────────────────────

_LOG_HANDLER_TAGS = ("musicstream_main_file", "musicstream_errors_file", "musicstream_console")


def _configure_logging() -> None:
    """Wire console + rotating file handlers onto the root logger.

    IDEMPOTENT and SELF-HEALING. We tag our handlers with a custom `_ms_tag`
    attribute so we can detect whether they're still attached after a foreign
    `dictConfig`/`basicConfig` call wipes the root handlers list. Uvicorn does
    exactly that: it imports `src.daemon:app` (running this module's import-
    time `_configure_logging()` call), then runs its OWN
    `logging.config.dictConfig(LOGGING_CONFIG)` AFTER ours, which replaces
    `root.handlers` with just uvicorn's stream handler. Result: our file
    handlers silently disappear and `/app/logs/musicstream.log` stops growing
    even though `docker logs` keeps streaming via uvicorn's handler.

    Calling `_configure_logging()` again from the FastAPI lifespan (which runs
    AFTER uvicorn's logging setup) re-attaches our handlers without
    duplicating them. The tag check is the only reliable way to distinguish
    our handlers from foreign ones across the dictConfig boundary.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    # Audit #33: custom formatter that defensively injects track_id when
    # missing. The filter approach (TrackContextFilter) covers the loggers
    # we own, but uvicorn replaces its own handlers AFTER our setup runs
    # — those records reach us without the field set, blowing up the
    # standard Formatter with KeyError. Subclassing format() is the only
    # bulletproof way to guarantee the field exists at format time.
    class _TrackIDSafeFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:  # noqa: A003
            if not hasattr(record, "track_id"):
                from src.logging_context import current_track_id
                tid = current_track_id()
                record.track_id = tid if tid is not None else "-"
            return super().format(record)

    fmt = _TrackIDSafeFormatter(
        "%(asctime)s %(levelname)-8s %(name)s [%(track_id)s] — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    # Idempotency: if all our tagged handlers are already on the root we have
    # nothing to do. This makes calling _configure_logging() multiple times
    # safe (no duplicate handlers, no duplicated log lines).
    existing_tags = {getattr(h, "_ms_tag", None) for h in root.handlers}
    if all(tag in existing_tags for tag in _LOG_HANDLER_TAGS):
        return

    # Some of our handlers might be attached, others wiped by a foreign
    # dictConfig. Drop ALL our previously-tagged handlers so we can re-add a
    # clean set; leave foreign handlers (uvicorn's StreamHandler etc.) alone
    # so console output keeps flowing.
    for h in list(root.handlers):
        if getattr(h, "_ms_tag", None) in _LOG_HANDLER_TAGS:
            try:
                h.close()
            except Exception:  # noqa: BLE001 — handler close failures are non-fatal
                pass
            root.removeHandler(h)

    from src.logging_context import BenignLibrespotDisconnectFilter, TrackContextFilter
    librespot_log = logging.getLogger("Librespot:Session")
    if not any(isinstance(f, BenignLibrespotDisconnectFilter) for f in librespot_log.filters):
        librespot_log.addFilter(BenignLibrespotDisconnectFilter())

    # Filter at root for our own loggers — keeps the contextvar lookup
    # cheap on the hot path.
    track_filter = TrackContextFilter()
    # Don't double-add the filter on re-runs.
    if not any(isinstance(f, TrackContextFilter) for f in root.filters):
        root.addFilter(track_filter)

    # Console handler
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(track_filter)
    console._ms_tag = "musicstream_console"  # type: ignore[attr-defined]
    root.addHandler(console)

    # Main rotating file handler — INFO and above, 5 MB × 3 backups.
    ms_handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "musicstream.log", maxBytes=5*1024*1024, backupCount=3,
        encoding="utf-8",
    )
    ms_handler.setFormatter(fmt)
    ms_handler.addFilter(track_filter)
    ms_handler._ms_tag = "musicstream_main_file"  # type: ignore[attr-defined]
    root.addHandler(ms_handler)

    # Dedicated errors handler (audit #21). Without this an WARNING/ERROR
    # spike from yt-dlp blows past the 5 MB cap and overwrites
    # earlier real errors that the operator needs for diagnosis. The
    # errors-only file rotates independently at 2 MB × 5 backups so the
    # post-mortem record is preserved across long noisy windows.
    err_handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / "errors.log", maxBytes=2*1024*1024, backupCount=5,
        encoding="utf-8",
    )
    err_handler.setFormatter(fmt)
    err_handler.setLevel(logging.WARNING)
    err_handler.addFilter(track_filter)
    err_handler._ms_tag = "musicstream_errors_file"  # type: ignore[attr-defined]
    root.addHandler(err_handler)

    # Uvicorn keeps its own loggers (`uvicorn`, `uvicorn.access`,
    # `uvicorn.error`) which have propagate=True by default but ALSO
    # carry their own StreamHandler that ships records to stderr.  Those
    # records bypass the root's filter chain.  Attach the filter to
    # uvicorn's loggers explicitly so even their own handlers see a
    # populated `track_id` field.
    for uvi_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvi_logger = logging.getLogger(uvi_name)
        uvi_logger.addFilter(track_filter)
        for handler in uvi_logger.handlers:
            handler.addFilter(track_filter)

_configure_logging()
logger = logging.getLogger("musicstream.daemon")


async def _log_handler_watchdog() -> None:
    """Periodically verify our file handlers are still on root and re-attach if not.

    We've observed file handlers being silently detached after FastAPI's
    lifespan completes — even though the in-process `_configure_logging()`
    calls succeed at module-import and lifespan-start. The exact culprit is
    upstream (likely uvicorn's logging.config.dictConfig running on a worker
    boundary or starlette's lifespan teardown semantics; the production
    behaviour is consistent: console keeps working, file handlers go silent
    within a minute of startup). Rather than chase the upstream cause, we
    treat the problem operationally: every 60 seconds, call the same
    idempotent `_configure_logging()` setup. If handlers are missing,
    they're re-attached; if all three are present (`musicstream_main_file`,
    `musicstream_errors_file`, `musicstream_console`), the call returns
    immediately. Worst case: 60s of file-log gap after a wipe, no duplicate
    log lines, no observable performance impact (one set check per minute).
    """
    interval = 60
    while True:
        try:
            _configure_logging()
        except Exception:  # noqa: BLE001 — watchdog must never crash
            # Last-ditch: log via print since our handlers may be the thing broken.
            import sys
            import traceback as _tb
            print("[log-watchdog] re-attach failed:", _tb.format_exc(), file=sys.stderr, flush=True)
        await asyncio.sleep(interval)

# ── Globals ───────────────────────────────────────────────────────────────────

scheduler = BackgroundScheduler(timezone=TIMEZONE)
_start_time = time.time()
_background_tasks: set = set()  # Strong refs to fire-and-forget tasks; asyncio only holds weakrefs and will GC unsupervised tasks mid-flight.
_manual_jobs: dict[str, dict[str, Any]] = {}
_startup_lock_conn: Any = None  # held for process lifetime when leader (T2)
_listen_history_sync_lock = threading.Lock()
_active_listen_history_runs: set[int] = set()
_tracemalloc_dump_lock = threading.Lock()

# ── Credential permission audit ───────────────────────────────────────────────

_CREDENTIAL_FILES_TO_AUDIT = [
    SPOTIFY_TOKEN_CACHE,
    "/app/data/librespot_credentials.json",
    "/app/cookies.txt",
]


def _audit_credential_permissions() -> None:
    """Warn (don't fail) when credential files are world- or group-readable.

    Bind-mounts inherit host umask. A token file at 0644 is readable by
    every user/process on the host with access to the directory — including
    monitoring sidecars, log scrapers, and unprivileged users on shared
    hosts. We log loudly so operators see it; we don't refuse to start
    because tightening the mode often requires host-level work the user
    can't do from inside the container.
    """
    for path in _CREDENTIAL_FILES_TO_AUDIT:
        if not path or not os.path.exists(path):
            continue
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError as exc:
            logger.debug("permission audit: cannot stat %r: %s", path, exc)
            continue
        if mode & 0o077:  # any group or world bit set
            logger.warning(
                "Credential file %r has permissive mode %#o — recommend `chmod 600 %s` "
                "(group/world bits are set; secrets are exposed to other users on the host).",
                path, mode, path,
            )

# ── Lifecycle ─────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Audit (this session): re-run _configure_logging AFTER uvicorn has
    # finished its own setup. Uvicorn's startup runs
    # `logging.config.dictConfig(LOGGING_CONFIG)` which wipes any handlers
    # we added at module-import time, including the rotating file handlers
    # for /app/logs/musicstream.log and /app/logs/errors.log. Re-running
    # here is idempotent (handlers carry an _ms_tag and we skip if already
    # attached) so the file handlers stay live for the entire process
    # lifetime, not just the brief window between import and uvicorn boot.
    _configure_logging()

    # D (2026-09-18): tracemalloc leak instrumentation, post-import so the
    # heavy FastAPI/SQLAlchemy/spotipy import graph isn't traced (it thrashes
    # for 6+ min with any non-trivial frame depth on Python 3.14).  Default
    # off; flip TRACEMALLOC_ENABLED=1 in .env to hunt a leak.  3 frames is
    # cheap and still enough to attribute an allocation to its call site.
    if os.environ.get("TRACEMALLOC_ENABLED", "0").lower() in ("1", "true", "yes", "on"):
        import tracemalloc
        if not tracemalloc.is_tracing():
            tracemalloc.start(int(os.environ.get("TRACEMALLOC_FRAMES", "3")))
            logger.info("tracemalloc: started with %d frames", int(os.environ.get("TRACEMALLOC_FRAMES", "3")))
        # Baseline snapshot right after startup so we have a t=0 point to diff
        # subsequent hourly snapshots against.  Deferred to a background task
        # so lifespan doesn't block on it (dump does file I/O + iteration).
        # 2026-09-18 fix: dump runs in a thread — tracemalloc.take_snapshot()
        # iterates every traced allocation and can take multi-second CPU under
        # load; keeping it in the asyncio event loop starves the FastAPI
        # /health endpoint and marks the daemon unhealthy under heavy startup.
        async def _initial_tracemalloc_baseline() -> None:
            await asyncio.sleep(3)  # let scheduler come up first
            try:
                await asyncio.to_thread(_tracemalloc_dump)
            except Exception:
                pass
        _tm_base = asyncio.create_task(_initial_tracemalloc_baseline())
        _background_tasks.add(_tm_base)
        _tm_base.add_done_callback(_background_tasks.discard)

    # The loop callback can safely start a thread; a raw signal handler cannot.
    # Keep RSS diagnostics available without enabling expensive heap tracing.
    try:
        import signal
        _loop = asyncio.get_running_loop()
        def _on_sigusr1() -> None:
            logger.info("SIGUSR1 received for memory dump")
            if _tracemalloc_dump_lock.locked():
                logger.info("Memory dump already in progress; signal coalesced")
                return
            try:
                threading.Thread(
                    target=_tracemalloc_dump,
                    name="tracemalloc-sigusr1",
                    daemon=True,
                ).start()
            except RuntimeError as exc:
                logger.warning("Cannot start memory dump thread: %s", exc)
        _loop.add_signal_handler(signal.SIGUSR1, _on_sigusr1)
        logger.info("SIGUSR1 handler registered for memory dumps")
    except (NotImplementedError, ValueError, AttributeError, OSError) as exc:
        logger.info("SIGUSR1 memory handler unavailable: %s", exc)

    # Step 1 & 2: DB + migrations
    logger.info("Initializing DB and running migrations...")
    try:
        from src.db import init_db, run_migrations, wait_for_db
        engine = wait_for_db()
        init_db(engine=engine)
        if _scheduler_external():
            logger.info("External scheduler owns migrations; skipping in daemon lifespan.")
        else:
            run_migrations()
        recovered = tasks.reconcile_download_intents()
        if recovered:
            logger.warning("Recovered %d interrupted download move(s).", recovered)
    except Exception as e:
        logger.error("DB initialization failed: %s", e)
        raise SystemExit(1) from e

    tasks.cleanup_stale_temp_files()
    
    if os.environ.get("SKIP_BACKGROUND_STARTUP", "false").lower() in ("1", "true", "yes", "on"):
        logger.info("Background startup sequence skipped via SKIP_BACKGROUND_STARTUP.")
    else:
        # Start background startup sequence
        _bg_task = asyncio.create_task(_background_startup())
        _background_tasks.add(_bg_task)
        _bg_task.add_done_callback(_background_tasks.discard)
    
    yield
    
    # Shutdown logic
    # P0-2: drain-on-shutdown. Signal the download sweeps to stop claiming new
    # work, then best-effort reset any rows still DOWNLOADING back to PENDING.
    # With P0-1's boot reset this closes the orphaned-row leak from both ends:
    # --workers 1 means no worker survives this process, so in-flight rows are
    # genuinely abandoned and must return to the queue.
    try:
        from src.ingestion.downloader import request_shutdown
        request_shutdown()
    except Exception as exc:  # noqa: BLE001 — shutdown must not raise
        logger.warning("Could not signal downloader shutdown: %s", exc)
    try:
        drained = tasks.reset_orphaned_downloads(all_rows=True)
        if drained:
            logger.info("Shutdown drain: reset %d in-flight DOWNLOADING row(s) -> PENDING", drained)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Shutdown drain reset failed: %s", exc)
    # D (2026-09-18): one final tracemalloc dump so we capture the peak
    # state right before restart clears it.  Cheap; ~10ms.
    try:
        _tracemalloc_dump()
    except Exception:
        pass
    if scheduler.running:
        scheduler.shutdown()
    try:
        if _startup_lock_conn is not None:
            _startup_lock_conn.close()
    except Exception as exc:  # noqa: BLE001 - shutdown must not raise
        logger.warning("Could not release startup lock: %s", exc)

async def _background_startup():
    """Run the 9-step startup sequence in the background."""
    try:
        # Permission audit on credential files. Bind-mounted secrets often
        # come over from the host with permissive mode bits because Docker
        # inherits the host's umask. We don't *enforce* a tight mode (many
        # users mount these from non-root accounts where chmod is awkward),
        # but we DO log a clear warning so the operator can fix it.
        _audit_credential_permissions()

        # Spawn the file-logger watchdog FIRST so any subsequent log line
        # has a fighting chance of landing on disk. See the docstring on
        # _configure_logging for why a one-shot re-run isn't enough.
        _wd_task = asyncio.create_task(_log_handler_watchdog())
        _background_tasks.add(_wd_task)
        _wd_task.add_done_callback(_background_tasks.discard)

        # P0-1: authoritative orphaned-download reset. Phase 1 (librespot) of
        # download_pipeline() claims rows into DOWNLOADING outside
        # the Phase-2 reset, so a hard restart mid-sweep strands queue slots
        # forever. --workers 1 guarantees no download worker survives a process
        # restart, so at boot we safely reset ALL 'downloading' rows to 'pending'
        # (no leaky 30-min heuristic). Must run before any sweep this boot.
        global _startup_lock_conn
        _startup_lock_conn = try_acquire_advisory_lock(STARTUP_ADVISORY_LOCK_KEY)
        _is_leader = _startup_lock_conn is not None
        logger.info("Startup leader lock: %s", "acquired" if _is_leader else "held by another worker")
        reset_n = await asyncio.to_thread(tasks.reset_orphaned_downloads, _is_leader)
        logger.info("Boot orphan-reset: %d stranded DOWNLOADING row(s) -> PENDING", reset_n)

        if _scheduler_external():
            logger.info("Step 3/9: APScheduler external (SCHEDULER_EXTERNAL); scheduler process owns cron jobs.")
        else:
            logger.info("Step 3/9: Starting APScheduler...")
            _register_scheduler_jobs()
            scheduler.start()

        _hb_task = asyncio.create_task(_broadcast_health())
        _background_tasks.add(_hb_task)
        _hb_task.add_done_callback(_background_tasks.discard)

        if _is_leader:
            _snapshot_task = asyncio.create_task(_health_snapshot_loop())
            _background_tasks.add(_snapshot_task)
            _snapshot_task.add_done_callback(_background_tasks.discard)

            _lb_heal_task = asyncio.create_task(_lb_discovery_self_heal_loop())
            _background_tasks.add(_lb_heal_task)
            _lb_heal_task.add_done_callback(_background_tasks.discard)

        logger.info("Scheduler running; startup maintenance continues in background.")

        # Wait for internet before doing anything that might require it (sync, backfill, discovery).
        from src.utils import wait_for_internet
        await asyncio.to_thread(wait_for_internet)

        logger.info("Step 4/9: Skipping legacy banner (UI-only now)")

        if not _is_leader:
            logger.info("Step 5/9: non-leader worker; startup maintenance belongs to the leader.")
        elif os.environ.get("SKIP_STARTUP_INTEGRITY", "true").lower() in ("1", "true", "yes", "on"):
            logger.info("Step 5/9: Integrity check SKIPPED on startup (runs Wed/Sun 05:00 via cron). Set SKIP_STARTUP_INTEGRITY=false to re-enable.")
        else:
            logger.info("Step 5/9: Running integrity check…")
            await asyncio.to_thread(tasks.integrity_check)

        logger.info("Step 6/9: Scheduling Spotify startup sync/backfill (parallel)…")
        if _is_leader:
            _spotify_task = asyncio.create_task(_spotify_startup_maintenance())
            _background_tasks.add(_spotify_task)
            _spotify_task.add_done_callback(_background_tasks.discard)

        logger.info("Step 7/9: Scheduling DB backup (parallel, fires immediately)…")
        # Step 7 fires-and-forgets in parallel for the same reason step 8 does:
        # a long download_pipeline() (can be hours when there's a backlog) must
        # not gate the backup. Previously backup ran sequentially AFTER download
        # pipeline finished — if the daemon restarted before that (Docker/host
        # instability, redeploys) the startup backup never fired. The daily
        # 05:00 cron backstop now limits exposure to under a day. pg_dump reads
        # an MVCC snapshot, so running it concurrently with active downloads
        # writing rows is safe.
        if _is_leader:
            _backup_task = asyncio.create_task(asyncio.to_thread(tasks.db_backup))
            _background_tasks.add(_backup_task)
            _backup_task.add_done_callback(_background_tasks.discard)

        # Step 8 fires-and-forgets in parallel so a long download_pipeline()
        # (can be hours when there's a backlog) doesn't starve discovery.
        # Previously step 7 awaited step 6 in series; a single multi-hour
        # download backlog would skip discovery for that whole boot, which
        # is how lb_discovery silently fell 7 days behind.
        logger.info("Step 8/9: Scheduling ListenBrainz discovery (parallel, fires immediately)…")
        if _is_leader:
            _lb_task = asyncio.create_task(asyncio.to_thread(tasks.listenbrainz_discovery))
            _background_tasks.add(_lb_task)
            _lb_task.add_done_callback(_background_tasks.discard)

        logger.info("Step 9/9: Running download pipeline…")
        # The pipeline records its own "startup" DaemonRun once it holds the
        # lock, so an overlapping scheduled tick cannot orphan it.
        if _is_leader:
            await asyncio.to_thread(tasks.download_pipeline, run_type="startup")
        else:
            logger.info("Step 9/9: non-leader worker; startup pipeline skipped.")

        logger.info("Daemon fully initialised. Scheduler running.")
    except Exception as exc:
        logger.error("Background startup failed: %s", exc, exc_info=True)


async def _spotify_startup_maintenance():
    """Run Spotify boot maintenance without blocking the download drain."""
    try:
        logger.info("Startup Spotify maintenance: refreshing token if expired...")
        await asyncio.to_thread(tasks.refresh_spotify_token_if_expired)

        logger.info("Startup Spotify maintenance: running incremental sync...")
        await asyncio.to_thread(tasks.spotify_incremental_sync)

        logger.info("Startup Spotify maintenance: running full backfill check...")
        await asyncio.to_thread(tasks.maybe_run_full_backfill)

        logger.info("Startup Spotify maintenance complete.")
    except Exception as exc:
        logger.error("Startup Spotify maintenance failed: %s", exc, exc_info=True)

app = FastAPI(title="Musicstream API", lifespan=lifespan)

_ROUTE_STATS: dict[str, dict[str, int]] = {}
_ROUTE_STATS_LOCK = threading.Lock()


def _route_stats_snapshot() -> dict[str, dict[str, int]]:
    with _ROUTE_STATS_LOCK:
        return {path: dict(stats) for path, stats in _ROUTE_STATS.items()}


@app.middleware("http")
async def _count_route_calls(request: Request, call_next):
    response = await call_next(request)
    route = request.scope.get("route")
    path = getattr(route, "path", None) or "unmatched"
    bucket = "ok" if response.status_code < 400 else "error"
    with _ROUTE_STATS_LOCK:
        stats = _ROUTE_STATS.setdefault(path, {"ok": 0, "error": 0})
        stats[bucket] += 1
    return response


# ── Auth (Bearer token) ───────────────────────────────────────────────────────
#
# DAEMON_API_TOKEN guards every mutating endpoint. SPEC §B13 required this and
# audit finding #6 confirmed the token was defined but never enforced — every
# POST was reachable by any tailnet host.
#
# Behaviour:
#   - DAEMON_API_TOKEN unset      → fail closed: HTTP 503 on protected routes.
#                                   Read-only GETs still serve so the dashboard
#                                   keeps working when an operator is mid-setup.
#   - Header missing              → HTTP 401
#   - Header wrong                → HTTP 403
#   - Header right                → request proceeds
#
# Comparison uses `secrets.compare_digest` to avoid leaking the token via
# response timing on long mismatches. The `Authorization: Bearer <token>`
# header is the single source of truth — there is no cookie fallback, no
# query-string fallback (the latter would re-introduce the very leak we
# fixed in #8).

from src.api.auth import (  # noqa: E402
    SESSION_COOKIE,
    SESSION_MAX_AGE_S,
    check_login_rate_limit,
    record_login_attempt,
    make_session_cookie_value,
    request_is_authenticated,
    require_auth,
    websocket_has_valid_token,
)
from src.api.pages import render_glance, render_login  # noqa: E402

_websocket_has_valid_token = websocket_has_valid_token  # compat alias




def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        return str(value)


def _manual_job_limit() -> int:
    try:
        return max(10, int(os.environ.get("MANUAL_JOB_HISTORY_LIMIT", "50")))
    except ValueError:
        return 50


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _scheduler_external() -> bool:
    return os.environ.get("SCHEDULER_EXTERNAL", "").lower() in ("1", "true", "yes", "on")


def _scheduler_is_running() -> bool:
    """In-process scheduler, or external scheduler process holding its lock."""
    if _scheduler_external():
        try:
            return advisory_lock_is_held(SCHEDULER_ADVISORY_LOCK_KEY)
        except Exception as exc:  # noqa: BLE001 - probe must never crash health
            logger.debug("External scheduler lock probe failed: %s", exc)
            return False
    return bool(scheduler.running)


def _parse_iso(value: Any) -> Any:
    if value is None or hasattr(value, "isoformat") and not isinstance(value, str):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _persist_manual_job(record: dict[str, Any]) -> None:
    """Best-effort DB mirror of a manual job (T2); never breaks the job flow."""
    try:
        from src.db import get_session
        from src.models import ManualJob

        with get_session() as session:
            row = (
                session.query(ManualJob)
                .filter(ManualJob.job_id == record["job_id"])
                .one_or_none()
            )
            if row is None:
                row = ManualJob(job_id=record["job_id"])
                session.add(row)
            row.kind = record["kind"]
            row.status = record["status"]
            row.result_json = (
                json.dumps(record["result"]) if record.get("result") is not None else None
            )
            row.error = record.get("error")
            row.queued_at = _parse_iso(record.get("queued_at")) or datetime.now(timezone.utc)
            row.started_at = _parse_iso(record.get("started_at"))
            row.completed_at = _parse_iso(record.get("completed_at"))
    except Exception as exc:  # noqa: BLE001 - DB mirror is optional (tests run DB-less)
        logger.debug("Manual job DB persist skipped for %s: %s", record.get("job_id"), exc)


def _merged_manual_jobs() -> list[dict[str, Any]]:
    """DB rows overlaid with live in-memory records (memory wins)."""
    merged: dict[str, dict[str, Any]] = {}
    try:
        from src.db import get_session
        from src.models import ManualJob

        with get_session() as session:
            rows = session.query(ManualJob).order_by(ManualJob.id.desc()).limit(500).all()
            for row in rows:
                merged[row.job_id] = {
                    "job_id": row.job_id,
                    "kind": row.kind,
                    "status": row.status,
                    "queued_at": row.queued_at.isoformat() if row.queued_at else None,
                    "started_at": row.started_at.isoformat() if row.started_at else None,
                    "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                    "error": row.error,
                    "result": json.loads(row.result_json) if row.result_json else None,
                }
    except Exception as exc:  # noqa: BLE001 - DB may be uninitialised in tests
        logger.debug("Manual job DB read skipped: %s", exc)
    merged.update(_manual_jobs)
    return list(merged.values())


def _job_view(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": record["job_id"],
        "kind": record["kind"],
        "status": record["status"],
        "queued_at": record["queued_at"],
        "started_at": record.get("started_at"),
        "completed_at": record.get("completed_at"),
        "error": record.get("error"),
        "result": record.get("result"),
    }


def _prune_manual_jobs() -> None:
    limit = _manual_job_limit()
    if len(_manual_jobs) <= limit:
        return
    ordered = sorted(_manual_jobs.values(), key=lambda r: r.get("queued_at") or "")
    for record in ordered[: max(0, len(ordered) - limit)]:
        task = record.get("task")
        if task is not None and not task.done():
            continue
        _manual_jobs.pop(record["job_id"], None)


def _start_background_job(kind: str, func: Callable[..., Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    job_id = f"{kind}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    record: dict[str, Any] = {
        "job_id": job_id,
        "kind": kind,
        "status": "queued",
        "queued_at": _utc_iso(),
        "started_at": None,
        "completed_at": None,
        "error": None,
        "result": None,
    }
    _manual_jobs[job_id] = record
    _persist_manual_job(record)

    async def _runner() -> None:
        record["status"] = "running"
        record["started_at"] = _utc_iso()
        try:
            result = await asyncio.to_thread(func, *args, **kwargs)
            record["result"] = _json_safe(result)
            record["status"] = "completed"
        except Exception as exc:
            logger.error("Background job %s failed: %s", job_id, exc, exc_info=True)
            record["error"] = f"{type(exc).__name__}: {exc}"[:500]
            record["status"] = "failed"
        finally:
            record["completed_at"] = _utc_iso()
            _persist_manual_job(record)
            _prune_manual_jobs()

    task = asyncio.create_task(_runner(), name=f"musicstream:{kind}")
    record["task"] = task
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    _prune_manual_jobs()
    return _job_view(record)


def _health_snapshot_paths() -> tuple[Path, Path]:
    base = Path(os.environ.get("HEALTH_SNAPSHOT_PATH", str(LOG_DIR / "health_snapshots.jsonl")))
    latest = Path(os.environ.get("HEALTH_LATEST_PATH", str(LOG_DIR / "health_latest.json")))
    return base, latest


def _write_health_snapshot(payload: dict[str, Any]) -> None:
    snapshot_path, latest_path = _health_snapshot_paths()
    max_bytes = _int_env("HEALTH_SNAPSHOT_MAX_BYTES", 1024 * 1024, minimum=1024)
    manual_jobs = list(_manual_jobs.values())
    snapshot = {
        **payload,
        "snapshot_at": _utc_iso(),
        "manual_jobs": {
            "total": len(manual_jobs),
            "active": sum(1 for job in manual_jobs if job.get("status") in ("queued", "running")),
        },
    }

    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    if snapshot_path.exists() and snapshot_path.stat().st_size > max_bytes:
        rotated = snapshot_path.with_suffix(snapshot_path.suffix + ".1")
        try:
            if rotated.exists():
                rotated.unlink()
            snapshot_path.replace(rotated)
        except OSError as exc:
            logger.warning("Could not rotate health snapshot timeline: %s", exc)

    line = json.dumps(snapshot, sort_keys=True, default=str)
    with snapshot_path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    latest_path.write_text(line + "\n", encoding="utf-8")


def _read_health_snapshots(limit: int = 50) -> list[dict[str, Any]]:
    from collections import deque

    snapshot_path, _ = _health_snapshot_paths()
    if not snapshot_path.exists():
        return []
    rows: deque[str] = deque(maxlen=max(1, min(limit, 500)))
    with snapshot_path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(line)
    snapshots = []
    for line in rows:
        try:
            snapshots.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return snapshots


def _build_deep_health_payload() -> dict[str, Any]:
    import sqlalchemy as _sa
    from src.db import get_session
    from src.models import DaemonRun

    reasons = []
    media_ready = (MEDIA_DIR.is_dir()
                   and (MEDIA_DIR / ".musicstream-ready").is_file()
                   and os.access(MEDIA_DIR, os.W_OK))
    if not media_ready:
        reasons.append("media-not-ready")
    db_ok = False
    try:
        with get_session() as s:
            s.execute(_sa.text("SELECT 1"))
            db_ok = True
    except (_sa.exc.SQLAlchemyError, RuntimeError, OSError) as exc:
        reasons.append("db-unreachable")
        logger.debug("Deep health DB probe failed: %s", exc)

    sched_ok = _scheduler_is_running()
    if not sched_ok:
        reasons.append("scheduler-not-running")

    last_started = None
    if db_ok:
        try:
            with get_session() as s:
                last_started = s.query(_sa.func.max(DaemonRun.started_at)).scalar()
        except (_sa.exc.SQLAlchemyError, RuntimeError, OSError) as exc:
            logger.debug("Deep health daemon-run probe failed: %s", exc)

    max_age = _int_env("DEEP_HEALTH_MAX_RUN_AGE_S", 26 * 3600, minimum=60)
    run_age_s = None
    run_fresh = False
    last_started_utc = _as_utc(last_started)
    if last_started_utc is not None:
        run_age_s = (datetime.now(timezone.utc) - last_started_utc).total_seconds()
        run_fresh = run_age_s <= max_age
    if db_ok and not run_fresh:
        reasons.append("last-run-stale")

    download_liveness = None
    if db_ok:
        try:
            download_liveness = tasks.get_download_liveness(
                daemon_uptime_seconds=time.time() - _start_time
            )
            if download_liveness.get("stale_downloading", 0) > 0:
                reasons.append("stale-downloading")
            if not download_liveness.get("progress_fresh", True):
                reasons.append("download-progress-stale")
        except Exception as exc:
            download_liveness = {"error": str(exc)[:500], "progress_fresh": False}
            reasons.append("download-liveness-error")

    spotify_token = None
    try:
        from src.ingestion.spotify_auth import token_freshness
        fresh = token_freshness()
        hours_left = fresh.get("hours_left")
        spotify_token = {
            "present": bool(fresh.get("present")),
            "hours_left": hours_left,
            "expired": bool(hours_left is not None and hours_left < 0),
        }
    except Exception as exc:
        spotify_token = {"present": False, "hours_left": None, "expired": True, "error": str(exc)[:500]}

    provider_limiter = get_adaptive_provider_limiter().compact_snapshot()
    from src.ingestion.scraper import spotify_api_auth_failed
    spotify_api_failed = spotify_api_auth_failed()
    if spotify_api_failed:
        reasons.append("spotify-api-auth-failed")

    degraded = bool(reasons)
    return {
        "status": "degraded" if degraded else "ok",
        "db": db_ok,
        "scheduler_running": sched_ok,
        "last_run_started_at": last_started_utc.isoformat() if last_started_utc else None,
        "last_run_age_seconds": int(run_age_s) if run_age_s is not None else None,
        "last_run_fresh": run_fresh,
        "download_liveness": download_liveness,
        "media_ready": media_ready,
        "spotify_token": spotify_token,
        "spotify_api_auth_failed": spotify_api_failed,
        "provider_limiter": provider_limiter,
        "reasons": reasons,
    }

# ── Background Tasks ──────────────────────────────────────────────────────────

async def _broadcast_health():
    while True:
        if not manager.active_connections:
            await asyncio.sleep(5)
            continue
        try:
            health = await asyncio.to_thread(_health_services)
            await manager.broadcast(json.dumps(health))
        except Exception as e:
            logger.error("Health broadcast error: %s", e)
        await asyncio.sleep(5)


def _health_services() -> list[dict[str, Any]]:
    """Build websocket telemetry from a live DB probe and scheduler state."""
    from src.db import get_session
    import sqlalchemy as _sa

    updated_at = datetime.now(timezone.utc).isoformat()
    started = time.perf_counter()
    try:
        with get_session() as session:
            session.execute(_sa.text("SELECT 1"))
        database = {
            "service": "Database", "status": "online",
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "updated_at": updated_at,
        }
    except Exception as exc:
        logger.debug("Websocket database probe failed: %s", exc)
        database = {
            "service": "Database", "status": "offline", "latency_ms": None,
            "updated_at": updated_at,
        }
    return [
        {"service": "Daemon", "status": "online", "latency_ms": None, "updated_at": updated_at},
        database,
        {
            "service": "Scheduler", "status": "online" if _scheduler_is_running() else "idle",
            "latency_ms": None, "updated_at": updated_at,
        },
    ]


async def _health_snapshot_loop():
    try:
        interval = max(30, int(os.environ.get("HEALTH_SNAPSHOT_INTERVAL_S", "300")))
    except ValueError:
        interval = 300
    while True:
        try:
            payload = await asyncio.to_thread(_build_deep_health_payload)
            await asyncio.to_thread(_write_health_snapshot, payload)
        except Exception as exc:
            logger.warning("Health snapshot write failed: %s", exc)
        await asyncio.sleep(interval)


def _tracemalloc_dump() -> None:
    """
    Append one JSON entry to /app/logs/tracemalloc.jsonl with the current
    top-15 memory allocators (grouped by lineno) plus the process RSS.

    D (2026-09-18): added to investigate the 16h daemon uptime bloat where
    RSS grew from ~126 MiB to ~502 MiB (98% of the 512 MiB limit) and
    starved the FastAPI HTTP server.  Reads /proc/self/status for RSS so
    we don't shell out. With tracing disabled, write only RSS and process
    identity; null heap totals explicitly indicate that no heap was traced.
    """
    import tracemalloc
    if not _tracemalloc_dump_lock.acquire(blocking=False):
        return
    try:
        started = time.monotonic()
        sampled_at = datetime.now(timezone.utc).isoformat()
        sampled_uptime = round(time.time() - _start_time, 1)
        tracing = tracemalloc.is_tracing()
        traced, traced_peak = tracemalloc.get_traced_memory() if tracing else (None, None)
        tracer = tracemalloc.get_tracemalloc_memory() if tracing else None
        rss_kb = 0
        try:
            with open("/proc/self/status") as _fh:
                for _line in _fh:
                    if _line.startswith("VmRSS:"):
                        rss_kb = int(_line.split()[1])
                        break
        except (OSError, ValueError):
            pass  # Non-Linux container — RSS just stays 0.

        # Filtering every trace copies the snapshot and can thrash a full cgroup.
        # Group first, then exclude the same leaf filenames from the small stats list.
        top = []
        if tracing:
            excluded = {tracemalloc.__file__, "<frozen importlib._bootstrap>", "<frozen importlib._bootstrap_external>"}
            snap = tracemalloc.take_snapshot()
            stats = snap.statistics("lineno")
            del snap
            top = [stat for stat in stats if stat.traceback[0].filename not in excluded][:15]
        top_entries: list[dict[str, Any]] = [
            {
                "size_mib": round(s.size / 1024 / 1024, 3),
                "count": s.count,
                "loc": str(s.traceback[0]),
            }
            for s in top
        ]
        entry: dict[str, Any] = {
            "ts": sampled_at,
            "pid": os.getpid(),
            "uptime_s": sampled_uptime,
            "rss_mib": round(rss_kb / 1024, 1),
            "tracing_enabled": tracing,
            "traced_mib": round(traced / 1024 / 1024, 1) if traced is not None else None,
            "traced_peak_mib": round(traced_peak / 1024 / 1024, 1) if traced_peak is not None else None,
            "tracer_mib": round(tracer / 1024 / 1024, 1) if tracer is not None else None,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
            "top": top_entries,
        }
        dump_path = Path(LOG_DIR / "tracemalloc.jsonl")
        dump_path.parent.mkdir(parents=True, exist_ok=True)
        with dump_path.open("a") as _fh:
            _fh.write(json.dumps(entry) + "\n")
        logger.info(
            "Memory dump: pid=%d RSS=%.1f MiB traced=%s MiB tracer=%s MiB duration=%.1f ms, top1=%s (%.2f MiB)",
            entry["pid"],
            entry["rss_mib"],
            entry["traced_mib"],
            entry["tracer_mib"],
            entry["duration_ms"],
            top_entries[0]["loc"] if top_entries else "n/a",
            top_entries[0]["size_mib"] if top_entries else 0.0,
        )
    except Exception as exc:  # noqa: BLE001 — instrumentation must never crash the daemon
        logger.warning("tracemalloc dump failed: %s", exc)
    finally:
        _tracemalloc_dump_lock.release()


def _monitor_download_progress() -> None:
    tasks.monitor_download_progress(daemon_uptime_seconds=time.time() - _start_time)


def _register_scheduler_jobs():
    register_jobs(
        scheduler,
        tasks,
        monitor_progress=_monitor_download_progress,
        listen_history_sync=_scheduled_listen_history_sync,
        tracemalloc_dump=_tracemalloc_dump,
    )

def _lb_discovery_overdue() -> bool:
    """
    Return True if the last successful ListenBrainz discovery run is older
    than 24 hours (or if there has never been one).  Uses lb_recommendations
    .fetched_at as the source of truth — that's the timestamp written for
    every row inserted by ListenBrainzDiscovery.run().
    """
    try:
        from src.db import get_session
        from src.models import LbRecommendation
        from sqlalchemy import func
        from sqlalchemy.exc import SQLAlchemyError
        with get_session() as session:
            last = session.query(func.max(LbRecommendation.fetched_at)).scalar()
        if last is None:
            return True
        return (datetime.now(timezone.utc) - last) > timedelta(hours=24)
    except (SQLAlchemyError, RuntimeError, OSError) as exc:
        logger.warning("Could not determine LB discovery overdue state: %s", exc)
        return False


def _self_heal_lb_discovery_if_overdue():
    """
    Defensive backfill for a missed daily 04:00 lb_discovery run.

    The in-memory scheduler cannot replay ticks missed while the process was
    stopped. The hourly watchdog calls this in the asyncio main loop; discovery
    itself runs on a worker thread so MusicBrainz's 1 req/s does not block it.
    """
    if not _lb_discovery_overdue():
        logger.info("LB discovery up-to-date; no self-heal needed.")
        return
    logger.warning("LB discovery overdue (>24h since last fetched_at); self-healing in background.")
    asyncio.get_running_loop().run_in_executor(None, tasks.listenbrainz_discovery)


async def _lb_discovery_self_heal_loop() -> None:
    """Check hourly for a missed LB discovery run and launch its backfill."""
    logger.info("ListenBrainz discovery self-heal watchdog started (hourly checks).")
    while True:
        await asyncio.sleep(3600)
        try:
            _self_heal_lb_discovery_if_overdue()
        except Exception as exc:
            logger.warning("LB discovery self-heal check failed: %s", exc, exc_info=True)

# ── API Routes ────────────────────────────────────────────────────────────────

@app.get("/health", include_in_schema=False)
def health():
    """Audit #32: liveness probe used by Docker healthcheck + uptime checks.

    Intentionally unauthenticated — Docker's HEALTHCHECK and external
    monitors must reach this without credentials. We deliberately do NOT
    surface internal state (DB row counts, queue depth, scheduler job IDs)
    here; that's reconnaissance. Just returns a structural OK plus a
    DB-reachable boolean so an outage in postgres trips the probe.
    """
    from src.db import get_session
    db_ok = False
    try:
        with get_session() as s:
            # SELECT 1 is the lightest-weight liveness check that still
            # round-trips through the connection pool.
            s.execute(__import__("sqlalchemy").text("SELECT 1"))
            db_ok = True
    except Exception:
        db_ok = False
    payload = {"status": "ok" if db_ok else "degraded", "db": db_ok}
    # Return 503 when degraded so HEALTHCHECK actually marks the container
    # unhealthy instead of cheerfully reporting 200 + `db: false`.
    if not db_ok:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/health/deep", include_in_schema=False, dependencies=[Depends(require_auth)])
async def health_deep():
    """P1-6: deep liveness probe for external monitoring (NOT Docker's healthcheck).

    Extends /health with scheduler liveness, daemon-run freshness, and DB-backed
    download progress liveness. Kept separate from the shallow /health so a
    wedged scheduler or stalled queue surfaces to monitors without making Docker
    restart the container on every transient hiccup.
    """
    payload = await asyncio.to_thread(_build_deep_health_payload)
    if payload["status"] != "ok":
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/api/musicstream/health/timeline", dependencies=[Depends(require_auth)])
async def health_timeline(limit: int = 50):
    try:
        limit = min(max(limit, 1), 500)
        return ApiResponse(data={"items": await asyncio.to_thread(_read_health_snapshots, limit)})
    except Exception as e:
        return ApiResponse(error=str(e))


@app.get(
    "/api/musicstream/stats",
    response_model=ApiResponse[TrackStats],
    dependencies=[Depends(require_auth)],
)
def get_stats():
    from src.db import get_session
    from src.models import Track
    from sqlalchemy import func
    try:
        with get_session() as session:
            counts: dict[str, int] = dict(
                session.query(Track.status, func.count())
                .group_by(Track.status)
                .all()
            )
            total = sum(counts.values())
            dl = counts.get("downloaded", 0)
            pend = counts.get("pending", 0)
            fail = sum(counts.get(status, 0) for status in (
                "failed", "failed_validation", "timed_out",
            ))
            active = counts.get("downloading", 0)
            
            stats = TrackStats(
                total_tracks=total,
                downloaded=dl,
                pending=pend,
                failed=fail,
                active=active,
                progress_pct=(dl / total * 100) if total > 0 else 0
            )
            return ApiResponse(data=stats)
    except Exception as e:
        return ApiResponse(error=str(e))

@app.get("/api/musicstream/burn-rate", dependencies=[Depends(require_auth)])
def get_burn_rate():
    """P2-7: download throughput + ETA. Surfaces downloads/hr (from successful
    attempts) and projected completion for the pending backlog so the operator
    can see whether the queue is converging and judge whether throughput is the
    binding constraint (informs the deferred multi-worker question)."""
    from datetime import timedelta
    from src.db import get_session
    from src.models import Track, DownloadAttempt
    from sqlalchemy import func
    try:
        with get_session() as session:
            now = datetime.now(timezone.utc)
            pending = session.query(Track).filter(Track.status == "pending").count()
            downloaded = session.query(Track).filter(Track.status == "downloaded").count()

            def _succ_since(hours: int) -> int:
                return session.query(func.count(DownloadAttempt.id)).filter(
                    DownloadAttempt.success.is_(True),
                    DownloadAttempt.method != "pipeline_pass",
                    DownloadAttempt.attempted_at > now - timedelta(hours=hours),
                ).scalar() or 0

            dl_1h = _succ_since(1)
            dl_24h = _succ_since(24)
            rate_1h = float(dl_1h)
            rate_24h = dl_24h / 24.0
            eta_days_1h = (pending / rate_1h / 24.0) if rate_1h > 0 else None
            eta_days_24h = (pending / rate_24h / 24.0) if rate_24h > 0 else None
            return ApiResponse(data={
                "pending": pending,
                "downloaded": downloaded,
                "downloads_last_1h": dl_1h,
                "downloads_last_24h": dl_24h,
                "rate_per_hour_recent": round(rate_1h, 1),
                "rate_per_hour_24h_avg": round(rate_24h, 1),
                "eta_days_at_recent_rate": round(eta_days_1h, 1) if eta_days_1h is not None else None,
                "eta_days_at_24h_rate": round(eta_days_24h, 1) if eta_days_24h is not None else None,
            })
    except Exception as e:
        return ApiResponse(error=str(e))

@app.get("/api/musicstream/tracks", dependencies=[Depends(require_auth)])
def get_tracks(status: str = "pending", limit: int = 100):
    from src.db import get_session
    from src.models import Track
    try:
        limit = min(max(limit, 1), 500)
        with get_session() as session:
            query = session.query(Track)
            if status == "failed":
                query = query.filter(Track.status.in_(["failed", "failed_validation", "timed_out"]))
            else:
                query = query.filter(Track.status == status)
            
            tracks = query.order_by(Track.updated_at.desc()).limit(limit).all()
            return ApiResponse(data=[{
                "id": t.id,
                "title": t.title,
                "artist": t.artist,
                "album": t.album,
                "status": t.status,
                "method": t.download_method,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None
            } for t in tracks])
    except Exception as e:
        return ApiResponse(error=str(e))

@app.get("/api/musicstream/metrics", dependencies=[Depends(require_auth)])
def get_metrics():
    from src.db import get_session
    from src.models import DownloadAttempt, DownloadAttemptAggregate
    from sqlalchemy import func
    try:
        with get_session() as session:
            results = session.query(
                func.coalesce(DownloadAttempt.method, "unknown"),
                DownloadAttempt.success,
                func.count(DownloadAttempt.id)
            ).group_by(
                func.coalesce(DownloadAttempt.method, "unknown"),
                DownloadAttempt.success,
            ).all()

            metrics = {}
            historical = session.query(
                DownloadAttemptAggregate.method,
                DownloadAttemptAggregate.success,
                DownloadAttemptAggregate.total_count,
            ).all()
            for method, success, count in [*historical, *results]:
                method = method or "unknown"
                if method not in metrics:
                    metrics[method] = {"success": 0, "fail": 0, "total": 0}
                if success:
                    metrics[method]["success"] += count
                else:
                    metrics[method]["fail"] += count
                metrics[method]["total"] += count

            data = []
            for method, stats in metrics.items():
                data.append({
                    "id": method,
                    "method": method,
                    "success": stats["success"],
                    "fail": stats["fail"],
                    "total": stats["total"],
                    "rate": round(stats["success"] / stats["total"] * 100, 1) if stats["total"] > 0 else 0
                })
            
            return ApiResponse(
                data=data,
                meta={
                    "provider_limiter": get_adaptive_provider_limiter().snapshot(),
                    "routes": _route_stats_snapshot(),
                },
            )
    except Exception as e:
        return ApiResponse(error=str(e))

@app.post("/admin/validate-invalid-tracks", dependencies=[Depends(require_auth)])
async def validate_invalid_tracks():
    return {"summary": await asyncio.to_thread(tasks.validate_invalid_tracks)}

@app.post("/admin/cleanup-orphans", dependencies=[Depends(require_auth)])
async def cleanup_orphans(dry_run: bool = True):
    return await asyncio.to_thread(tasks.cleanup_orphans, dry_run=dry_run)


@app.post("/admin/cleanup-invalid-tracks", dependencies=[Depends(require_auth)])
async def cleanup_invalid_tracks(dry_run: bool = True):
    return await asyncio.to_thread(tasks.cleanup_invalid_tracks, dry_run=dry_run)


def _artwork_report_data() -> dict[str, Any]:
    from sqlalchemy import func, or_
    from src.db import get_session
    from src.models import Track

    missing = or_(Track.cover_art_url.is_(None), func.trim(Track.cover_art_url) == "")
    with get_session() as session:
        total = session.query(Track).count()
        missing_total = session.query(Track).filter(missing).count()
        covered = total - missing_total
        albums = session.query(
            func.coalesce(Track.album, "Unknown album").label("album"),
            func.count(Track.id).label("count"),
        ).filter(missing).group_by(Track.album).order_by(func.count(Track.id).desc()).limit(20).all()
        artists = session.query(
            func.coalesce(Track.artist, "Unknown artist").label("artist"),
            func.count(Track.id).label("count"),
        ).filter(missing).group_by(Track.artist).order_by(func.count(Track.id).desc()).limit(20).all()
    percentage = round(covered * 100 / total, 1) if total else 100.0
    return {
        "database": {
            "total_tracks": total,
            "with_cover_art": covered,
            "missing_cover_art": missing_total,
            "coverage_percentage": percentage,
        },
        "embedded_artwork": {"with_cover_art": covered, "missing_cover_art": missing_total},
        "missing_by_album": [{"album": album, "count": count} for album, count in albums],
        "missing_by_artist": [{"artist": artist, "count": count} for artist, count in artists],
        "summary": {"artwork_health": "healthy" if not missing_total else "degraded"},
    }

@app.get("/api/artwork-report", dependencies=[Depends(require_auth)])
async def artwork_report():
    return await asyncio.to_thread(_artwork_report_data)

@app.post("/api/artwork-refresh", dependencies=[Depends(require_auth)])
async def artwork_refresh(mode: str = "missing", limit: int = 10, dry_run: int = 0):
    if mode not in ("missing", "all"):
        raise HTTPException(status_code=400, detail="Invalid mode")
    if limit <= 0:
        raise HTTPException(status_code=400, detail="Invalid limit")
    
    from src.ingestion.artwork_checker import generate_folder_jpgs
    is_dry_run = bool(dry_run)
    result = await asyncio.to_thread(generate_folder_jpgs, mode, limit, is_dry_run)
    return result

@app.post("/api/musicstream/sync", dependencies=[Depends(require_auth)])
async def trigger_sync():
    job = _start_background_job("spotify_sync", tasks.spotify_incremental_sync)
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}"})


def _run_listen_history_sync(run_id: int) -> dict[str, Any]:
    from src.discovery.listenbrainz_history import run_listenbrainz_history_sync

    try:
        return run_listenbrainz_history_sync(run_id)
    finally:
        with _listen_history_sync_lock:
            _active_listen_history_runs.discard(run_id)


def _scheduled_listen_history_sync() -> None:
    """Daily automatic history sync; shares the manual trigger's run registry.

    A running-but-not-active run is a leftover from a killed process: reclaim
    it as interrupted so create_sync_run resumes it instead of skipping forever.
    """
    from src.db import get_session
    from src.discovery.listenbrainz_history import create_sync_run
    from src.models import ListenHistorySyncRun

    with _listen_history_sync_lock:
        with get_session() as session:
            latest = (
                session.query(ListenHistorySyncRun)
                .order_by(ListenHistorySyncRun.id.desc())
                .first()
            )
            if latest is not None and latest.status == "running":
                if latest.id in _active_listen_history_runs:
                    logger.info("ListenBrainz history sync already running (run %s); skipping scheduled run.", latest.id)
                    return
                latest.status = "partial"
                latest.last_error = "interrupted"
            run = create_sync_run(session)
            run_id = run.id
        _active_listen_history_runs.add(run_id)

    try:
        result = _run_listen_history_sync(run_id)
        logger.info("Scheduled ListenBrainz history sync complete: %s", result)
    except Exception as exc:
        logger.error("Scheduled ListenBrainz history sync failed: %s", exc, exc_info=True)


@app.post(
    "/api/musicstream/listenbrainz-history/sync",
    dependencies=[Depends(require_auth)],
)
async def trigger_listenbrainz_history_sync():
    from src.db import get_session
    from src.discovery.listenbrainz_history import create_sync_run
    from src.models import ListenHistorySyncRun

    with _listen_history_sync_lock:
        with get_session() as session:
            latest = (
                session.query(ListenHistorySyncRun)
                .order_by(ListenHistorySyncRun.id.desc())
                .first()
            )
            if (
                latest is not None
                and latest.status == "running"
                and latest.id not in _active_listen_history_runs
            ):
                latest.status = "partial"
                latest.last_error = "interrupted"
            if latest is not None and latest.status == "running":
                return ApiResponse(data={"run_id": latest.id, "status": "running"})

            run = create_sync_run(session)
            run_id = run.id
        _active_listen_history_runs.add(run_id)

    try:
        _start_background_job(
            "listenbrainz_history",
            _run_listen_history_sync,
            run_id,
        )
    except Exception as exc:
        with _listen_history_sync_lock:
            _active_listen_history_runs.discard(run_id)
        with get_session() as session:
            run = session.get(ListenHistorySyncRun, run_id)
            if run is not None:
                run.status = "failed"
                run.last_error = "background_job_start_failed"
        logger.exception("Could not start ListenBrainz history job")
        raise HTTPException(status_code=500, detail="Could not start history sync") from exc
    return ApiResponse(data={"run_id": run_id, "status": "running"})


@app.get(
    "/api/musicstream/listenbrainz-history",
    dependencies=[Depends(require_auth)],
)
async def list_listenbrainz_history(limit: int = 100, cursor: Optional[str] = None):
    from sqlalchemy import and_, or_
    from src.db import get_session
    from src.models import ListenHistoryEvent, ListenHistorySyncRun

    limit = max(1, min(limit, 200))
    cursor_filter = None
    if cursor:
        try:
            timestamp_text, event_id_text = cursor.split(":", 1)
            cursor_timestamp = datetime.fromtimestamp(int(timestamp_text), timezone.utc)
            cursor_id = int(event_id_text)
            if cursor_id < 1:
                raise ValueError
            cursor_filter = or_(
                ListenHistoryEvent.listened_at < cursor_timestamp,
                and_(
                    ListenHistoryEvent.listened_at == cursor_timestamp,
                    ListenHistoryEvent.id < cursor_id,
                ),
            )
        except (ValueError, OverflowError, OSError):
            raise HTTPException(status_code=400, detail="Invalid history cursor")

    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    with get_session() as session:
        query = session.query(ListenHistoryEvent).filter(
            ListenHistoryEvent.listened_at >= cutoff,
        )
        if cursor_filter is not None:
            query = query.filter(cursor_filter)
        rows = (
            query.order_by(
                ListenHistoryEvent.listened_at.desc(),
                ListenHistoryEvent.id.desc(),
            )
            .limit(limit + 1)
            .all()
        )
        latest_run = (
            session.query(ListenHistorySyncRun)
            .order_by(ListenHistorySyncRun.id.desc())
            .first()
        )

        has_more = len(rows) > limit
        items = rows[:limit]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            listened_at = last.listened_at
            if listened_at.tzinfo is None:
                listened_at = listened_at.replace(tzinfo=timezone.utc)
            next_cursor = f"{int(listened_at.timestamp())}:{last.id}"
        return ApiResponse(data={
            "items": [{
                "id": event.id,
                "listened_at": event.listened_at.isoformat(),
                "track_id": event.track_id,
                "recording_mbid": event.recording_mbid,
                "track_name": event.track_name,
                "artist_name": event.artist_name,
                "release_name": event.release_name,
            } for event in items],
            "next_cursor": next_cursor,
            "sync": (
                {
                    "run_id": latest_run.id,
                    "status": latest_run.status,
                    "pages_processed": latest_run.pages_processed,
                    "events_imported": latest_run.events_imported,
                    "last_error": latest_run.last_error,
                }
                if latest_run is not None else None
            ),
        })


@app.get(
    "/api/musicstream/listenbrainz-history/export",
    dependencies=[Depends(require_auth)],
)
async def export_listenbrainz_history(format: str = "json"):
    from src.db import get_session
    from src.models import ListenHistoryEvent

    if format not in {"json", "csv"}:
        raise HTTPException(status_code=400, detail="Format must be json or csv")
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)

    if format == "csv":
        def csv_safe(value: str) -> str:
            # Spreadsheet formula cells must not execute on open (OWASP).
            if value.lstrip(" ")[:1] in {"=", "+", "-", "@", "\t", "\r"}:
                return "'" + value
            return value

        def csv_rows():
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            writer.writerow([
                "listened_at", "track_name", "artist_name", "release_name",
                "recording_mbid", "track_id",
            ])
            yield buffer.getvalue()
            with get_session() as session:
                events = (
                    session.query(ListenHistoryEvent)
                    .filter(ListenHistoryEvent.listened_at >= cutoff)
                    .order_by(ListenHistoryEvent.listened_at.desc(), ListenHistoryEvent.id.desc())
                    .yield_per(500)
                )
                for event in events:
                    buffer.seek(0)
                    buffer.truncate(0)
                    writer.writerow([
                        event.listened_at.isoformat(),
                        csv_safe(event.track_name),
                        csv_safe(event.artist_name),
                        csv_safe(event.release_name or ""),
                        csv_safe(event.recording_mbid or ""),
                        event.track_id or "",
                    ])
                    yield buffer.getvalue()

        return StreamingResponse(
            csv_rows(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="listenbrainz-history.csv"'},
        )

    def json_rows():
        yield "["
        first = True
        with get_session() as session:
            events = (
                session.query(ListenHistoryEvent)
                .filter(ListenHistoryEvent.listened_at >= cutoff)
                .order_by(ListenHistoryEvent.listened_at.desc(), ListenHistoryEvent.id.desc())
                .yield_per(500)
            )
            for event in events:
                row = {
                    "listened_at": event.listened_at.isoformat(),
                    "track_name": event.track_name,
                    "artist_name": event.artist_name,
                    "release_name": event.release_name,
                    "recording_mbid": event.recording_mbid,
                    "track_id": event.track_id,
                }
                yield ("" if first else ",") + json.dumps(row, ensure_ascii=False)
                first = False
        yield "]"

    return StreamingResponse(
        json_rows(),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="listenbrainz-history.json"'},
    )


@app.delete(
    "/api/musicstream/listenbrainz-history",
    dependencies=[Depends(require_auth)],
)
async def delete_listenbrainz_history():
    from src.db import get_session
    from src.models import ListenHistoryEvent

    with get_session() as session:
        deleted = session.query(ListenHistoryEvent).delete(synchronize_session=False)
    return ApiResponse(data={"deleted": deleted})


@app.get("/api/musicstream/jobs", dependencies=[Depends(require_auth)])
async def list_musicstream_jobs(limit: int = 20):
    limit = max(1, min(limit, 100))
    jobs = sorted(_merged_manual_jobs(), key=lambda r: r.get("queued_at") or "", reverse=True)
    return ApiResponse(data={"items": [_job_view(job) for job in jobs[:limit]]})


@app.get("/api/musicstream/jobs/{job_id}", dependencies=[Depends(require_auth)])
async def get_musicstream_job(job_id: str):
    job = _manual_jobs.get(job_id)
    if job is None:
        job = next((r for r in _merged_manual_jobs() if r["job_id"] == job_id), None)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return ApiResponse(data=_job_view(job))

@app.post("/api/musicstream/full-backfill", dependencies=[Depends(require_auth)])
async def trigger_full_backfill():
    """Run the one-time catch-up: saved albums + followed artists' discographies.
    Heavy. Returns immediately; check /api/musicstream/stats for progress."""
    job = _start_background_job("spotify_full_backfill", tasks.maybe_run_full_backfill)
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}", "watch": "/api/musicstream/stats"})

@app.post("/api/musicstream/saved-albums-sync", dependencies=[Depends(require_auth)])
async def trigger_saved_albums():
    job = _start_background_job("spotify_saved_albums_sync", tasks.spotify_saved_albums_sync)
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}"})

@app.post("/api/musicstream/followed-artists-sync", dependencies=[Depends(require_auth)])
async def trigger_followed_artists():
    job = _start_background_job("spotify_followed_artists_sync", tasks.spotify_followed_artists_sync)
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}"})

@app.post("/api/musicstream/liked-artists-expand", dependencies=[Depends(require_auth)])
async def trigger_liked_artists_expand(batch: int = 50):
    """LIKED_ARTISTS_EXPAND_V1: manual trigger. ?batch=N to override default 50."""
    job = _start_background_job("spotify_liked_artists_expand", tasks.spotify_liked_artists_expand, batch)
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}", "batch": batch})


@app.post("/api/musicstream/tracks/requeue-stale", dependencies=[Depends(require_auth)])
async def requeue_stale_tracks(stale_after_minutes: Optional[int] = None):
    count = await asyncio.to_thread(tasks.requeue_stale_downloads, stale_after_minutes)
    return ApiResponse(data={"requeued": count, "stale_after_minutes": stale_after_minutes or tasks.stale_download_minutes()})

@app.post("/api/musicstream/integrity", dependencies=[Depends(require_auth)])
async def trigger_integrity():
    job = _start_background_job("integrity", tasks.integrity_check)
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}"})


@app.post("/api/musicstream/backup", dependencies=[Depends(require_auth)])
async def trigger_backup():
    job = _start_background_job("backup", tasks.db_backup)
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}"})

@app.post("/api/musicstream/tracks/reset-failed", dependencies=[Depends(require_auth)])
def reset_failed():
    from src.db import get_session
    try:
        with get_session() as session:
            count = tasks.reset_failed_tracks(session)
            return ApiResponse(data={"reset_count": count})
    except Exception as e:
        return ApiResponse(error=str(e))

@app.post("/api/musicstream/tracks/{track_id}/block", dependencies=[Depends(require_auth)])
def block_track_endpoint(track_id: int):
    """§W3 T13: quarantine a track (inert everywhere until unblocked)."""
    from src.db import get_session
    try:
        with get_session() as session:
            ok = tasks.block_track(session, track_id)
            if not ok:
                return ApiResponse(error=f"track {track_id} not found")
            return ApiResponse(data={"id": track_id, "blocked": True})
    except Exception as e:
        return ApiResponse(error=str(e))

@app.post("/api/musicstream/tracks/{track_id}/unblock", dependencies=[Depends(require_auth)])
def unblock_track_endpoint(track_id: int):
    """§W3 T13: release a quarantined track back to PENDING."""
    from src.db import get_session
    try:
        with get_session() as session:
            ok = tasks.unblock_track(session, track_id)
            session.commit()
            if not ok:
                return ApiResponse(error=f"track {track_id} not found")
            return ApiResponse(data={"id": track_id, "blocked": False})
    except Exception as e:
        return ApiResponse(error=str(e))

@app.post("/api/musicstream/upgrade-pass", dependencies=[Depends(require_auth)])
def upgrade_pass_endpoint():
    """§W3 T20: requeue sub-cutoff MP3s so the next download pass upgrades them."""
    from src.db import get_session
    try:
        with get_session() as session:
            count = tasks.upgrade_pass(session)
            return ApiResponse(data={"requeued": count})
    except Exception as e:
        return ApiResponse(error=str(e))

_RECONCILE_LOCK = threading.Lock()


def _reconcile_disk_job(dry_run: bool) -> dict[str, Any]:
    """Runs in a worker thread; releases the lock the endpoint acquired."""
    from src.db import get_session
    from src.services import reconcile
    try:
        with get_session() as session:
            return reconcile.reconcile_disk(session, str(MEDIA_DIR), dry_run=dry_run)
    finally:
        _RECONCILE_LOCK.release()


@app.post("/api/musicstream/reconcile-disk", dependencies=[Depends(require_auth)])
async def reconcile_disk_endpoint(dry_run: bool = True):
    """E: link valid unowned files on disk to file-less tracks and drop
    exact-duplicate ``.orphan-*`` copies. ``dry_run=true`` (default) only reports.
    Walks the whole library, so it runs as a background job (result in
    ``/api/musicstream/jobs/{job_id}``). One run at a time: concurrent applies
    could link one file to two tracks."""
    if not _RECONCILE_LOCK.acquire(blocking=False):
        return ApiResponse(error="A disk reconcile is already running; try again when it finishes.")
    try:
        job = _start_background_job("reconcile_disk", _reconcile_disk_job, dry_run)
    except Exception:
        _RECONCILE_LOCK.release()
        raise
    return ApiResponse(data={**job, "queued": True, "status_url": f"/api/musicstream/jobs/{job['job_id']}"})

@app.post("/api/musicstream/discover-weekly", dependencies=[Depends(require_auth)])
def discover_weekly_endpoint():
    """§W3 T21–T23: fetch LB weekly playlists, resolve, queue missing, export m3u."""
    from src.db import get_session
    try:
        from src.discovery.discover_weekly import DiscoverWeekly
        engine = DiscoverWeekly()
        with get_session() as session:
            summary = engine.run(session)
            session.commit()
        return ApiResponse(data=summary)
    except Exception as e:
        logger.error("discover-weekly failed: %s", e, exc_info=True)
        return ApiResponse(error=str(e))

@app.get("/api/musicstream/library", dependencies=[Depends(require_auth)])
def library(
    q: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    format: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
):
    """§W3 T24: read-only library search for the dashboard Library tab."""
    from sqlalchemy import or_

    from src.db import get_session
    from src.models import Track
    try:
        page = max(page, 1)
        page_size = min(max(page_size, 1), 200)
        with get_session() as session:
            query = session.query(Track)
            if q:
                like = f"%{q}%"
                query = query.filter(
                    or_(
                        Track.title.ilike(like),
                        Track.artist.ilike(like),
                        Track.album.ilike(like),
                    )
                )
            if artist:
                query = query.filter(Track.artist.ilike(f"%{artist}%"))
            if album:
                query = query.filter(Track.album.ilike(f"%{album}%"))
            if format:
                query = query.filter(Track.format == format.lower())
            if status:
                query = query.filter(Track.status == status)
            total = query.count()
            rows = (
                query.order_by(Track.artist.asc(), Track.album.asc(), Track.title.asc())
                .offset((page - 1) * page_size)
                .limit(page_size)
                .all()
            )
            items = [
                {
                    "id": t.id,
                    "title": t.title,
                    "artist": t.artist,
                    "album": t.album,
                    "status": t.status,
                    "format": t.format,
                    "blocked": bool(t.blocked),
                    "duration_ms": t.duration_ms,
                    "file_path": t.file_path,
                }
                for t in rows
            ]
            return ApiResponse(
                data={"items": items, "total": total, "page": page, "page_size": page_size}
            )
    except Exception as e:
        return ApiResponse(error=str(e))

# ── Spotify Auth ──────────────────────────────────────────────────────────────

_SCOPES = "playlist-read-private playlist-read-collaborative user-library-read user-follow-read user-read-recently-played"
_REDIRECT_URI = "http://127.0.0.1:9079/auth/spotify/callback"

# Single in-flight auth_manager kept alive between /auth/spotify/login and
# /auth/spotify/callback so the PKCE code_verifier generated at login time is
# the same one used at exchange time. Without this, each request rebuilt the
# manager and the exchange failed silently with code_verifier mismatch.
_active_auth_manager: Optional[object] = None


def _persist_spotify_token_cache(token: dict) -> None:
    """Write in place so the single-file Docker bind mount keeps the new token."""
    with open(SPOTIFY_TOKEN_CACHE, "w", encoding="utf-8") as cache_file:
        json.dump(token, cache_file)
        cache_file.flush()
        os.fsync(cache_file.fileno())
    os.chmod(SPOTIFY_TOKEN_CACHE, 0o600)


def _get_auth_manager(*, fresh: bool = False):
    """Reuse the active auth manager unless *fresh* is set (login start)."""
    global _active_auth_manager
    if _active_auth_manager is None or fresh:
        if SPOTIFY_CLIENT_SECRET:
            _active_auth_manager = SpotifyOAuth(
                client_id=SPOTIFY_CLIENT_ID,
                client_secret=SPOTIFY_CLIENT_SECRET,
                redirect_uri=_REDIRECT_URI,
                scope=_SCOPES,
                cache_handler=CacheFileHandler(cache_path=SPOTIFY_TOKEN_CACHE),
                open_browser=False,
                requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
            )
        else:
            _active_auth_manager = SpotifyPKCE(
                client_id=SPOTIFY_CLIENT_ID,
                redirect_uri=_REDIRECT_URI,
                scope=_SCOPES,
                cache_handler=CacheFileHandler(cache_path=SPOTIFY_TOKEN_CACHE),
                open_browser=False,
                requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
            )
    return _active_auth_manager

@app.get(
    "/auth/spotify/login",
    operation_id="spotify_login_get",
)
async def spotify_login(request: Request):
    # NOTE: This route is intentionally NOT gated by `require_auth`.
    # It's the OAuth bootstrap — the browser hits it as a top-level
    # navigation (window.location = "/auth/spotify/login"), so there's
    # no opportunity to attach an Authorization header.  The protection
    # surface here is the Spotify OAuth flow itself: Spotify only
    # redirects to our pre-registered callback URI, and the callback
    # validates the code against a fresh PKCE code_verifier we hold
    # in-process for the lifetime of this single login attempt.
    # Anyone who hits /auth/spotify/login can ONLY trigger a redirect
    # to accounts.spotify.com — not authenticate as someone else.
    if not SPOTIFY_CLIENT_ID:
        logger.error("Spotify login failed: SPOTIFY_CLIENT_ID missing")
        raise HTTPException(status_code=500, detail="SPOTIFY_CLIENT_ID missing")

    auth_manager = _get_auth_manager(fresh=True)
    auth_url = auth_manager.get_authorize_url()
    logger.info("Initiating Spotify OAuth: %s", auth_url)
    # 303 (See Other) forces GET on the redirect target. RedirectResponse's
    # default 307 preserves method, so a POST from the dashboard form would
    # POST to accounts.spotify.com/authorize and trigger Spotify's "Oops!"
    # error page (it only serves GET there).
    return RedirectResponse(auth_url, status_code=303)

@app.post(
    "/auth/spotify/login",
    operation_id="spotify_login_post",
)
async def spotify_login_post(request: Request):
    # Same bootstrap as GET (dashboard form POST); distinct route so FastAPI
    # generates a unique, deterministic OpenAPI operationId per method.
    return await spotify_login(request)

@app.get("/auth/spotify/callback")
async def spotify_callback(code: Optional[str] = None, error: Optional[str] = None):
    import urllib.parse as _up
    if error:
        logger.error("Spotify callback returned error: %s", error)
        return RedirectResponse("/?error=" + _up.quote(error))

    if not code:
        logger.warning("Spotify callback hit without code or error")
        return RedirectResponse("/?error=no_code")

    auth_manager = _get_auth_manager()
    logger.info("Spotify callback code received; verifier_present=%s", bool(getattr(auth_manager, "code_verifier", None)))
    try:
        # OAuth must exchange this callback's code even if a stale cache claims
        # to be valid; otherwise Spotipy returns the old rejected access token.
        token = await asyncio.to_thread(
            auth_manager.get_access_token, code=code, check_cache=False,
        )
        if token:
            from src.ingestion.scraper import clear_spotify_api_auth_failure
            cached = auth_manager.get_cached_token() or {}
            if not isinstance(cached, dict):
                logger.error("Spotify token exchange returned an invalid cache payload")
                return RedirectResponse("/?error=token_cache_invalid")
            try:
                _persist_spotify_token_cache(cached)
            except OSError as exc:
                logger.error("Could not persist Spotify token cache: %s", exc)
                return RedirectResponse("/?error=token_cache_write_failed")
            clear_spotify_api_auth_failure()
            scope = cached.get("scope", "") if isinstance(cached, dict) else ""
            logger.info("Spotify token exchange succeeded; cached_scope=%r", scope)
            logger.info("Spotify token successfully obtained via UI flow. scope=%r", scope)
            return RedirectResponse("/?auth=ok")
        logger.error("Spotify token exchange returned no token")
        return RedirectResponse("/?error=token_none")
    except Exception as exc:
        logger.error("Failed to exchange Spotify code: %s", exc, exc_info=True)
        msg = f"{type(exc).__name__}: {exc}"[:200]
        return RedirectResponse("/?error=" + _up.quote(msg))

@app.get("/api/musicstream/auth/status", dependencies=[Depends(require_auth)])
async def get_auth_status(request: Request):
    global _active_auth_manager

    if not SPOTIFY_CLIENT_ID:
        return ApiResponse(data={"status": "missing_config", "client_id": None})
    from src.ingestion.spotify_auth import token_freshness

    token_refreshed = False
    fresh = token_freshness()
    hours_left = fresh.get("hours_left")
    expired_or_missing = (not fresh.get("present")) or (hours_left is not None and hours_left < 0)
    if expired_or_missing:
        result = await asyncio.to_thread(tasks.refresh_spotify_token_if_expired)
        token_refreshed = bool(result.get("refreshed"))
        if token_refreshed:
            _active_auth_manager = None
        fresh = token_freshness()
        hours_left = fresh.get("hours_left")

    auth_manager = _get_auth_manager()
    is_valid = auth_manager.validate_token(auth_manager.get_cached_token()) is not None
    if not is_valid and fresh.get("present") and hours_left is not None and hours_left >= 0:
        _active_auth_manager = None
        auth_manager = _get_auth_manager()
        is_valid = auth_manager.validate_token(auth_manager.get_cached_token()) is not None

    # degraded = needs human action: invalid token or EXPIRED cache entry.
    # A low-but-positive hours_left is normal (access tokens live ~1h); the
    # hourly probe + refresher handle rolling it forward automatically.
    expired = hours_left is not None and hours_left < 0
    degraded = (not is_valid) or expired or (not fresh.get("present"))
    return ApiResponse(data={
        "status": "authenticated" if is_valid else "needs_auth",
        "client_id": SPOTIFY_CLIENT_ID,
        "redirect_uri": _REDIRECT_URI,
        "token_hours_left": hours_left,
        "token_degraded": degraded,
        "token_refreshed": token_refreshed,
    })

# ── WebSockets ────────────────────────────────────────────────────────────────

@app.websocket("/ws/health")
async def websocket_endpoint(websocket: WebSocket):
    if not _websocket_has_valid_token(websocket):
        await websocket.close(code=4401)
        return
    await manager.connect(websocket, subprotocol="musicstream.v1")
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(websocket)

# ── Minimal pages (T3.1v2/T4.1) ───────────────────────────────────────────────
# Server-rendered glance + login replace the React SPA (T3.2 deletes
# frontend/ + static/). Unknown paths 404 as JSON; no files are served.

@app.get("/login", include_in_schema=False)
async def login_page(request: Request):
    if request_is_authenticated(request):
        return RedirectResponse("/", status_code=303)
    next_path = request.query_params.get("next") or "/"
    return HTMLResponse(
        render_login(next_path=next_path, error=request.query_params.get("error", ""))
    )


@app.post("/auth/token", include_in_schema=False)
async def login_token(request: Request):
    if not DAEMON_API_TOKEN:
        return JSONResponse({"error": "DAEMON_API_TOKEN not configured"}, status_code=503)
    import urllib.parse as _up

    client_ip = request.client.host if request.client else "unknown"
    is_json = "application/json" in request.headers.get("content-type", "")
    if not check_login_rate_limit(client_ip):
        if is_json:
            return JSONResponse({"error": "Too many login attempts"}, status_code=429)
        return RedirectResponse("/login?error=" + _up.quote("Too many attempts; wait a minute"), status_code=303)
    record_login_attempt(client_ip)
    token = ""
    next_path = "/"
    if is_json:
        try:
            body = await request.json()
            token = str(body.get("token") or "")
            next_path = str(body.get("next") or "/")
        except Exception:  # noqa: BLE001 - malformed JSON body is just a bad login
            token = ""
    else:
        import urllib.parse as _up2

        params = _up2.parse_qs((await request.body()).decode("utf-8", "replace"))
        token = (params.get("token") or [""])[0]
        next_path = (params.get("next") or ["/"])[0]
    parsed_next = _up.urlparse(next_path)
    if (
        parsed_next.scheme or parsed_next.netloc
        or not next_path.startswith("/") or next_path.startswith("//")
        or "\\" in next_path
    ):
        next_path = "/"
    if not _secrets.compare_digest(token, DAEMON_API_TOKEN):
        if is_json:
            return JSONResponse({"error": "Invalid token"}, status_code=401)
        return RedirectResponse(
            "/login?error=" + _up.quote("Invalid token") + "&next=" + _up.quote(next_path),
            status_code=303,
        )
    resp = RedirectResponse(next_path, status_code=303)
    resp.set_cookie(
        SESSION_COOKIE, make_session_cookie_value(),
        httponly=True, samesite="lax", path="/", max_age=SESSION_MAX_AGE_S,
    )
    return resp


@app.post("/auth/logout", include_in_schema=False)
async def logout_token():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/", include_in_schema=False)
async def glance(request: Request):
    if not request_is_authenticated(request):
        return RedirectResponse("/login?next=/", status_code=303)
    stats_resp = await asyncio.to_thread(get_stats)
    burn_resp = await asyncio.to_thread(get_burn_rate)
    auth_resp = await get_auth_status(request)
    health = await asyncio.to_thread(_build_deep_health_payload)
    jobs = [
        _job_view(r)
        for r in sorted(_merged_manual_jobs(), key=lambda r: r.get("queued_at") or "", reverse=True)[:3]
    ]
    banner = ""
    banner_is_error = False
    if request.query_params.get("auth") == "ok":
        banner = "Spotify re-login succeeded."
    elif request.query_params.get("error"):
        banner = "Spotify login failed: " + request.query_params["error"]
        banner_is_error = True
    def _as_dict(value: Any) -> dict[str, Any]:
        if hasattr(value, "model_dump"):
            return value.model_dump()
        return value or {}

    return HTMLResponse(
        render_glance(
            stats=_as_dict(stats_resp.data),
            burn=_as_dict(burn_resp.data),
            health_status=str(health.get("status", "unknown")),
            auth=_as_dict(auth_resp.data),
            jobs=jobs,
            banner=banner,
            banner_is_error=banner_is_error,
        )
    )


@app.get("/{full_path:path}")
async def not_found(full_path: str):
    return JSONResponse({"error": "Not found. Minimal pages: / and /login"}, status_code=404)
