"""Standalone scheduler process (T2).

Owns cron registration so uvicorn workers can scale beyond 1 on a single
host. Sole holder of SCHEDULER_ADVISORY_LOCK_KEY; sole runner of Alembic
migrations in the split topology (daemon lifespan still migrates when
SCHEDULER_EXTERNAL is unset, for dev/CLI paths).

Run: python -m src.scheduler_main
"""
from __future__ import annotations

import logging
import signal
import threading
import time

logger = logging.getLogger("musicstream.scheduler")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    from apscheduler.schedulers.background import BackgroundScheduler

    from src.core import config as _config
    from src.core import tasks
    from src.core.scheduler import (
        SCHEDULER_ADVISORY_LOCK_KEY,
        register_jobs,
        try_acquire_advisory_lock,
    )
    from src.db import init_db, run_migrations, wait_for_db

    engine = wait_for_db(max_retries=30, backoff_s=5.0)
    init_db(engine=engine)
    run_migrations()

    # Exactly one scheduler process: retry until the advisory lock is ours.
    lock_conn = None
    while lock_conn is None:
        lock_conn = try_acquire_advisory_lock(SCHEDULER_ADVISORY_LOCK_KEY)
        if lock_conn is None:
            logger.info("Scheduler lock held elsewhere; retrying in 10s...")
            time.sleep(10)
    logger.info("Scheduler lock acquired; registering jobs.")

    # daemon module owns the listen-history lock/active-run registry shared
    # with the manual trigger endpoint; import it for the scheduled wrapper.
    import src.daemon as daemon_mod

    started_at = time.monotonic()
    scheduler = BackgroundScheduler(timezone=_config.TIMEZONE)
    register_jobs(
        scheduler,
        tasks,
        monitor_progress=lambda: tasks.monitor_download_progress(
            daemon_uptime_seconds=time.monotonic() - started_at
        ),
        listen_history_sync=daemon_mod._scheduled_listen_history_sync,
        tracemalloc_dump=lambda: None,  # RSS tracing is a daemon-process concern
    )
    scheduler.start()
    logger.info("Scheduler process running with %d jobs.", len(scheduler.get_jobs()))

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_a: stop.set())
    signal.signal(signal.SIGINT, lambda *_a: stop.set())
    try:
        while not stop.wait(timeout=1):
            pass
    finally:
        scheduler.shutdown(wait=False)
        try:
            lock_conn.close()
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            logger.warning("Could not release scheduler lock: %s", exc)


if __name__ == "__main__":
    main()
