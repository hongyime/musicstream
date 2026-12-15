"""Tier0 librespot sidecar worker (T5.2).

Runs ONLY the librespot pre-sweep in its own container so the daemon and
scheduler images never carry librespot or its pure-Python protobuf
workaround. Claims/heartbeats/tagging/organising all reuse the existing
DownloadOrchestrator machinery (src/ingestion/downloader.py); this loop
just calls download_pending_librespot in time-boxed chunks forever.
The scheduler/daemon set TIER0_EXTERNAL=1 to skip their in-process phase.

Run: python -m src.tier0_worker
"""
from __future__ import annotations

import logging
import os
import signal
import time

logger = logging.getLogger("musicstream.tier0")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    from src.db import get_session, init_db, wait_for_db
    from src.ingestion.claims import is_shutting_down, request_shutdown
    from src.ingestion.downloader import DownloadOrchestrator
    from src.ingestion.librespot_session import LIBRESPOT_AVAILABLE

    engine = wait_for_db(max_retries=30, backoff_s=5.0)
    init_db(engine=engine)

    def _stop(*_args: object) -> None:
        request_shutdown()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    if not LIBRESPOT_AVAILABLE:
        logger.warning("Tier0 disabled (ENABLE_TIER0 off); worker idles. Set ENABLE_TIER0=true + Spotify Premium credentials to enable.")

    chunk_seconds = float(os.environ.get("TIER0_CHUNK_SECONDS", "600"))
    pipelined = os.environ.get("TIER0_PIPELINED", "true").lower() in ("1", "true", "yes", "on")
    encode_workers = int(os.environ.get("TIER0_ENCODE_WORKERS", "3"))
    orchestrator = DownloadOrchestrator()
    logger.info("Tier0 worker running (chunk=%ss).", chunk_seconds)
    while not is_shutting_down():
        try:
            with get_session() as session:
                if pipelined:
                    downloaded, failed = orchestrator.download_pending_librespot_pipelined(
                        session, max_seconds=chunk_seconds, encode_workers=encode_workers,
                    )
                else:
                    downloaded, failed = orchestrator.download_pending_librespot(
                        session, max_seconds=chunk_seconds,
                    )
        except Exception as exc:  # noqa: BLE001 - worker must survive a bad chunk
            logger.error("Tier0 chunk failed (continuing): %s", exc, exc_info=True)
            downloaded, failed = 0, 0
        if downloaded or failed:
            logger.info("Tier0 chunk done: downloaded=%d failed=%d", downloaded, failed)
        # download_pending_librespot returns quickly when no candidates
        # remain; sleep so an idle library does not spin the DB.
        for _ in range(20):
            if is_shutting_down():
                break
            time.sleep(1)
    logger.info("Tier0 worker stopping (shutdown signalled).")


if __name__ == "__main__":
    main()
