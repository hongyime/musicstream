import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.core.config import (
    MEDIA_DIR,
    SPOTIFY_CLIENT_ID,
)

from src.core.jobs._common import _AUDIO_DOWNLOAD_EXTENSIONS, _QUARANTINED_AUDIO_RE, _run_spotify_task, logger

def listenbrainz_discovery() -> None:
    """Run ListenBrainz discovery and export the m3u portable playlist."""
    logger.info("Running ListenBrainz discovery.")
    try:
        from src.db import get_session
        from src.discovery.listenbrainz import ListenBrainzDiscovery
        discovery = ListenBrainzDiscovery()
        with get_session() as session:
            new_tracks = discovery.run(session)
        logger.info("ListenBrainz discovery complete: %d new tracks", new_tracks)

        if new_tracks > 0 and os.environ.get("LB_ARTIST_EXPANSION", "true").lower() in ("1", "true", "yes", "on"):
            try:
                _expand_lb_track_artists()
            except Exception as exc:
                logger.warning("LB artist-discography expansion failed (non-fatal): %s", exc)

    except Exception as exc:
        logger.error("ListenBrainz discovery failed: %s", exc, exc_info=True)


def orphan_file_inventory(
    media_dir: str | os.PathLike[str] | None = None,
    *,
    sample_limit: int = 25,
) -> dict[str, Any]:
    """Report media files without a DB owner and DB paths whose files are missing.

    This routine is read-only. It scans only audio files and the timestamped
    ``.orphan-<unix timestamp>`` files created by the organiser. A missing or
    unavailable media root is an error rather than an empty inventory, which
    avoids reporting every downloaded row as missing when the media mount is down.
    """
    from src.db import get_session
    from src.models import Track

    root = Path(media_dir) if media_dir is not None else Path(MEDIA_DIR)
    if not root.is_dir():
        raise FileNotFoundError(f"Media root is unavailable: {root}")

    sample_limit = max(0, int(sample_limit))

    def path_key(value: str | os.PathLike[str]) -> str:
        return os.path.normcase(os.path.abspath(os.fspath(value)))

    referenced_paths: set[str] = set()
    missing_file_count = 0
    missing_file_samples: list[dict[str, Any]] = []
    with get_session() as session:
        rows = (
            session.query(Track.id, Track.status, Track.file_path)
            .filter(Track.file_path.isnot(None), Track.file_path != "")
            .order_by(Track.id)
            .yield_per(500)
        )
        for track_id, status, stored_path in rows:
            stored_path = str(stored_path)
            referenced_paths.add(path_key(stored_path))
            if not Path(stored_path).is_file():
                missing_file_count += 1
                if len(missing_file_samples) < sample_limit:
                    missing_file_samples.append({
                        "track_id": track_id,
                        "status": status,
                        "file_path": stored_path,
                    })

    orphan_file_count = 0
    orphan_file_samples: list[str] = []
    scan_error_count = 0
    scan_error_samples: list[str] = []

    def record_scan_error(error: OSError) -> None:
        nonlocal scan_error_count
        scan_error_count += 1
        if len(scan_error_samples) < sample_limit:
            scan_error_samples.append(str(error))

    for directory, subdirectories, filenames in os.walk(
        root, followlinks=False, onerror=record_scan_error,
    ):
        subdirectories[:] = [
            name for name in subdirectories
            if not (Path(directory) / name).is_symlink()
        ]
        for filename in filenames:
            path = Path(directory) / filename
            if not path.is_file():
                continue
            lower_name = filename.lower()
            if path.suffix.lower() not in _AUDIO_DOWNLOAD_EXTENSIONS and not _QUARANTINED_AUDIO_RE.search(lower_name):
                continue
            if path_key(path) in referenced_paths:
                continue
            orphan_file_count += 1
            if len(orphan_file_samples) < sample_limit:
                orphan_file_samples.append(str(path))

    return {
        "media_root": str(root),
        "orphan_file_count": orphan_file_count,
        "orphan_file_samples": orphan_file_samples,
        "missing_file_count": missing_file_count,
        "missing_file_samples": missing_file_samples,
        "scan_error_count": scan_error_count,
        "scan_error_samples": scan_error_samples,
    }


def log_orphan_file_inventory() -> dict[str, Any] | None:
    """Run and log a read-only orphan inventory for the scheduler."""
    try:
        inventory = orphan_file_inventory()
    except Exception as exc:
        logger.warning("Orphan file inventory failed: %s", exc, exc_info=True)
        return None

    logger.info(
        "Orphan file inventory (dry-run): orphan_files=%d missing_files=%d "
        "scan_errors=%d orphan_samples=%s missing_samples=%s",
        inventory["orphan_file_count"],
        inventory["missing_file_count"],
        inventory["scan_error_count"],
        inventory["orphan_file_samples"],
        inventory["missing_file_samples"],
    )
    return inventory


def _plan_artist_expansion(
    artist_names: list[str], existing_lower: set[str], max_artists: int,
) -> list[str]:
    if max_artists <= 0:
        return []
    picked: list[str] = []
    seen: set[str] = set()
    for name in artist_names:
        key = (name or "").strip().lower()
        if not key or key in existing_lower or key in seen:
            continue
        seen.add(key)
        picked.append(name)
        if len(picked) >= max_artists:
            break
    return picked


def _expand_lb_track_artists(lookback_hours: int = 24, max_artists: int | None = None) -> None:
    """For LB-discovered tracks (spotify_uri starts with 'mb:') ingested in the
    last *lookback_hours*, search Spotify by artist name and pull that artist's
    full discography. Skips artists who already have an ARTIST source.

    Capped at *max_artists* (default LB_ARTIST_EXPANSION_MAX_ARTISTS or 50)
    NEW artists per run to bound API usage and backlog growth.
    """
    from src.db import get_session
    from src.models import Track, Source, SourceType

    if max_artists is None:
        max_artists = int(os.environ.get("LB_ARTIST_EXPANSION_MAX_ARTISTS", "50"))
    max_albums = int(os.environ.get("LB_ARTIST_EXPANSION_MAX_ALBUMS", "200"))

    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    with get_session() as session:
        recent_lb_artists = (
            session.query(Track.artist)
            .filter(Track.spotify_uri.like("mb:%"))
            .filter(Track.created_at >= cutoff)
            .distinct()
            .all()
        )
        artist_names = [row[0] for row in recent_lb_artists if row[0]]

        existing_artist_sources = {
            s.name.strip().lower() if s.name else ""
            for s in session.query(Source).filter(Source.source_type == SourceType.ARTIST.value).all()
        }
        new_artist_names = _plan_artist_expansion(artist_names, existing_artist_sources, max_artists)

    if not new_artist_names:
        logger.info("LB artist expansion: nothing new to expand")
        return

    logger.info("LB artist expansion: resolving %d new artists via Spotify", len(new_artist_names))

    def _work() -> None:
        from src.ingestion.scraper import SpotifyScraper

        try:
            scraper = SpotifyScraper(client_id=SPOTIFY_CLIENT_ID)
            sp = scraper.sp
        except Exception as exc:
            logger.warning("LB artist expansion: cannot init Spotify client: %s", exc)
            return

        total_new_tracks = 0
        expanded = 0
        for name in new_artist_names:
            try:
                search_resp = sp.search(q=f'artist:"{name}"', type="artist", limit=1)
            except Exception as exc:
                logger.debug("LB artist expansion: search failed for %r: %s", name, exc)
                continue
            items = ((search_resp or {}).get("artists") or {}).get("items") or []
            if not items:
                logger.debug("LB artist expansion: no Spotify match for %r", name)
                continue
            artist = items[0]
            artist_id = artist.get("id")
            artist_name = artist.get("name") or name
            if not artist_id:
                continue
            try:
                with get_session() as session:
                    added = scraper.expand_artist_discography(
                        session, artist_id, artist_name, max_albums=max_albums,
                    )
                total_new_tracks += added
                expanded += 1
            except Exception as exc:
                logger.warning("LB artist expansion: expand_artist_discography(%r) failed: %s", artist_name, exc)

        logger.info(
            "LB artist expansion complete: expanded %d/%d artists, %d new tracks queued",
            expanded, len(new_artist_names), total_new_tracks,
        )

    _run_spotify_task("ListenBrainz artist expansion", _work)


def discover_weekly_task() -> None:
    """§W3 T21–T23 cron wrapper: fetch → resolve → queue → export m3u."""
    try:
        from src.db import get_session
        from src.discovery.discover_weekly import DiscoverWeekly
        engine = DiscoverWeekly()
        with get_session() as session:
            summary = engine.run(session)
            session.commit()
        for pl in summary.get("playlists", []):
            logger.info(
                "[DISCOVER_WEEKLY] %s — entries=%d resolved=%d queued=%d",
                pl["name"], pl["entries"], pl["resolved_local"], pl["queued_missing"],
            )
    except Exception as exc:
        logger.error("Discover-weekly task failed: %s", exc, exc_info=True)
