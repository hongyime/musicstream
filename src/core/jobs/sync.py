
from src.core.config import (
    SPOTIFY_CLIENT_ID,
)

from src.core.jobs._common import _run_spotify_task, logger, pause_on_no_internet

@pause_on_no_internet
def spotify_incremental_sync() -> None:
    """Run Spotify incremental sync and log new track count."""
    logger.info("Running Spotify incremental sync.")
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.incremental_sync(session)

        new_tracks = _run_spotify_task("Spotify incremental sync", _work)
        if new_tracks is not None:
            logger.info("Spotify incremental sync complete: %d new tracks", new_tracks)
    except Exception as exc:
        logger.error("Spotify incremental sync failed: %s", exc, exc_info=True)


@pause_on_no_internet


@pause_on_no_internet
def spotify_saved_albums_sync() -> None:
    """Pull every Spotify Saved Album and upsert all its tracks."""
    logger.info("Running Spotify saved-albums sync.")
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.saved_albums_sync(session)

        new_tracks = _run_spotify_task("Spotify saved-albums sync", _work)
        if new_tracks is not None:
            logger.info("Spotify saved-albums sync complete: %d new tracks", new_tracks)
    except Exception as exc:
        logger.error("Spotify saved-albums sync failed: %s", exc, exc_info=True)


@pause_on_no_internet


@pause_on_no_internet
def spotify_followed_artists_sync() -> None:
    """Pull every followed artist's full discography (heavy weekly sweep)."""
    logger.info("Running Spotify followed-artists sync.")
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.followed_artists_sync(session)

        new_tracks = _run_spotify_task("Spotify followed-artists sync", _work)
        if new_tracks is not None:
            logger.info("Spotify followed-artists sync complete: %d new tracks", new_tracks)
    except Exception as exc:
        logger.error("Spotify followed-artists sync failed: %s", exc, exc_info=True)


@pause_on_no_internet


@pause_on_no_internet
def spotify_liked_artists_expand(batch_size: int = 50) -> None:
    """LIKED_ARTISTS_EXPAND_V1: discography-expand artists from Liked Songs +
    Saved Albums, including appears_on (guest features). Bounded daily job —
    chips away at the long tail without bursting the Spotify rate limiter."""
    logger.info("Running Spotify liked-artists expand (batch=%d).", batch_size)
    try:
        def _work():
            from src.db import get_session
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.liked_artists_expand(session, batch_size=batch_size)

        result = _run_spotify_task("Spotify liked-artists expand", _work)
        if result is not None:
            logger.info(
                "Spotify liked-artists expand complete: %d artists, %d new tracks, %d remaining",
                result.get("artists_expanded", 0),
                result.get("new_tracks", 0),
                result.get("remaining", 0),
            )
    except Exception as exc:
        logger.error("Spotify liked-artists expand failed: %s", exc, exc_info=True)


@pause_on_no_internet


@pause_on_no_internet
def maybe_run_full_backfill() -> int:
    """One-time catch-up: if the DB has no album/artist sources yet, run a full
    backfill so saved-albums and followed-artists data lands. Idempotent — once
    the sources exist, this is a no-op on every subsequent boot.

    Returns the number of new tracks ingested (0 if skipped).
    """
    try:
        from src.db import get_session
        from src.models import Source, SourceType

        with get_session() as session:
            existing = (
                session.query(Source)
                .filter(Source.source_type.in_([SourceType.ALBUM.value, SourceType.ARTIST.value]))
                .count()
            )
        if existing > 0:
            logger.info("Full backfill skip: %d album/artist sources already exist", existing)
            return 0

        logger.info("Full backfill: no album/artist sources yet — running one-time catch-up")

        def _work():
            from src.ingestion.scraper import SpotifyScraper
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            with get_session() as session:
                return scraper.full_backfill(session)

        new_tracks = _run_spotify_task("Spotify full backfill", _work)
        if new_tracks is None:
            return 0
        logger.info("Full backfill complete: %d new tracks", new_tracks)
        return new_tracks
    except Exception as exc:
        logger.error("Full backfill failed (non-fatal): %s", exc, exc_info=True)
        return 0
