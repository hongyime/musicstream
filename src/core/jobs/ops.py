import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Any

from sqlalchemy.exc import SQLAlchemyError

from src.core.jobs._common import logger

_YTDLP_TIER_METHODS = ("tier2_ytdlp_ytm", "tier4_ytdlp_youtube")
_TIER_DEGRADED_RATE = 0.5
_TIER_MIN_SAMPLES = 20


def _probe_ytdlp() -> bool:
    """Smoke-test the installed yt_dlp copy (import + YoutubeDL init)."""
    try:
        import yt_dlp

        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}):
            pass
        return True
    except Exception as exc:  # noqa: BLE001 - probe must report ANY broken install
        logger.warning("[YTDLP] probe failed: %s", exc)
        return False


def _tier_success_rate_24h() -> Optional[float]:
    """Tier2/4 attempt success rate over 24h, or None when data is thin."""
    try:
        from src.db import get_session
        from src.models import DownloadAttempt

        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        with get_session() as session:
            rows = (
                session.query(DownloadAttempt.success)
                .filter(
                    DownloadAttempt.attempted_at >= cutoff,
                    DownloadAttempt.method.in_(_YTDLP_TIER_METHODS),
                )
                .all()
            )
    except (SQLAlchemyError, RuntimeError, OSError) as exc:
        logger.debug("[YTDLP] tier success-rate probe skipped: %s", exc)
        return None
    if len(rows) < _TIER_MIN_SAMPLES:
        return None
    return sum(1 for (ok,) in rows if ok) / len(rows)


def _notify(title: str, detail: str) -> None:
    try:
        from src.services.notify import notify_failure

        notify_failure(title, detail=detail)
    except (ImportError, RuntimeError, OSError, ValueError) as exc:
        logger.debug("[YTDLP] notify skipped: %s", exc)


def update_ytdlp() -> Optional[dict[str, Any]]:
    """Daily yt-dlp drift check against PyPI (no in-place upgrade) + canary.

    yt-dlp breaks against YouTube changes every few weeks (Tier 2/4 went to
    100% failure once, 2026-08-25). The old job ran ``pip install --upgrade``
    inside the container, which could never help: the downloader imports
    ``yt_dlp`` in-process (a new on-disk copy is ignored until restart), the
    container runs as non-root, and the image is rebuilt from the
    requirements.txt pin anyway. Instead, report drift loudly so the operator
    bumps the pin and rebuilds.

    Canary additions (T8): probe the installed copy, alert via webhook on
    drift / probe failure / Tier2+4 success-rate collapse. Rollback for a bad
    pin bump is: restore the previous yt-dlp pin in requirements.txt and
    rebuild the daemon/scheduler images.

    Returns ``{"installed", "latest", "drift", "probe_ok",
    "tier_success_rate_24h"}``, or None if PyPI is unreachable.
    """
    import requests
    import yt_dlp.version

    installed = str(yt_dlp.version.__version__)
    try:
        resp = requests.get("https://pypi.org/pypi/yt-dlp/json", timeout=10)
        resp.raise_for_status()
        latest = str(resp.json()["info"]["version"])
    except Exception as exc:  # noqa: BLE001 — advisory check; never fatal
        logger.info("[YTDLP] PyPI version check skipped: %s", exc)
        return None

    probe_ok = _probe_ytdlp()
    rate = _tier_success_rate_24h()
    drift = latest != installed
    if drift:
        logger.warning(
            "[YTDLP] installed %s but PyPI has %s — bump yt-dlp in requirements.txt "
            "and rebuild the daemon image",
            installed, latest,
        )
        _notify(
            "yt-dlp drift",
            f"installed {installed}, PyPI {latest}. Bump the pin in "
            f"requirements.txt and rebuild. probe_ok={probe_ok}",
        )
    else:
        logger.info("[YTDLP] up to date (%s)", installed)
    if not probe_ok:
        _notify(
            "yt-dlp probe failed",
            f"Installed yt_dlp {installed} failed its smoke probe; "
            "Tier2/4 downloads will fail until the image is rebuilt.",
        )
    if rate is not None and rate < _TIER_DEGRADED_RATE:
        _notify(
            "yt-dlp tiers degraded",
            f"Tier2/4 success rate {rate:.0%} over 24h (installed {installed}, "
            f"latest {latest}). If this followed a pin bump, roll back the "
            "yt-dlp pin in requirements.txt and rebuild.",
        )
    return {
        "installed": installed,
        "latest": latest,
        "drift": drift,
        "probe_ok": probe_ok,
        "tier_success_rate_24h": rate,
    }


def archive_manifest_scheduled() -> Optional[dict[str, Any]]:
    """Daily bounded archive-manifest resume (owner decision 2026-12-15).

    The long detached manifest run dies whenever its container is
    recreated; checkpoint/resume makes that safe, and this cron makes it
    automatic. A flock on <output>.lock skips the tick if a manual
    detached run is still going (concurrent writers would corrupt the
    partial file).
    """
    import fcntl

    from src.core.config import MEDIA_DIR
    from src.db import get_session
    from src.scripts.archive_manifest import run_manifest

    output = Path(os.environ.get("ARCHIVE_MANIFEST_PATH", "/app/data/archive-manifest.jsonl"))
    partial_path = output.with_name(output.name + ".partial")
    if not partial_path.exists():
        logger.info("[ARCHIVE] no in-progress partial manifest; nothing to resume")
        return None
    output.parent.mkdir(parents=True, exist_ok=True)
    lock_path = output.with_name(output.name + ".lock")
    with lock_path.open("a") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.info("[ARCHIVE] manifest already running; skipping scheduled tick")
            return None
        max_seconds = float(os.environ.get("ARCHIVE_MANIFEST_MAX_SECONDS", "600"))
        with get_session() as session:
            result = run_manifest(
                session, output, MEDIA_DIR,
                max_seconds=max_seconds, resume=True,
            )
        logger.info("[ARCHIVE] scheduled manifest tick done: %s", result)
        return result
