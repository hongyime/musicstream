from typing import Optional, Any


from src.core.jobs._common import logger

def update_ytdlp() -> Optional[dict[str, Any]]:
    """Daily yt-dlp drift check against PyPI (no in-place upgrade).

    yt-dlp breaks against YouTube changes every few weeks (Tier 2/4 went to
    100% failure once, 2026-08-25). The old job ran ``pip install --upgrade``
    inside the container, which could never help: the downloader imports
    ``yt_dlp`` in-process (a new on-disk copy is ignored until restart), the
    container runs as non-root, and the image is rebuilt from the
    requirements.txt pin anyway. Instead, report drift loudly so the operator
    bumps the pin and rebuilds.

    Returns ``{"installed", "latest", "drift"}``, or None if PyPI is unreachable.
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

    drift = latest != installed
    if drift:
        logger.warning(
            "[YTDLP] installed %s but PyPI has %s — bump yt-dlp in requirements.txt "
            "and rebuild the daemon image",
            installed, latest,
        )
    else:
        logger.info("[YTDLP] up to date (%s)", installed)
    return {"installed": installed, "latest": latest, "drift": drift}
