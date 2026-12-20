"""
musicstream/ingestion/scraper.py — Spotify OAuth ingestion

Scrapes a user's entire Spotify library (playlists + liked songs) into
PostgreSQL using spotipy with Spotify OAuth.

Supports:
  - full_backfill()     : scrape everything from scratch
  - incremental_sync()  : compare snapshot_ids, fetch only changed playlists

PRD §7.3.1 album_artist rule:
  - "Various Artists" only for compilation albums (album_type == "compilation")
  - Otherwise album_artist = primary artist name
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import requests
import spotipy
import urllib3.exceptions
from spotipy.cache_handler import CacheFileHandler
from spotipy.oauth2 import SpotifyOAuth, SpotifyPKCE
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.config import SPOTIFY_CLIENT_SECRET, SPOTIFY_HTTP_TIMEOUT_SECONDS
from src.exceptions import SpotifyRateLimitError
from src.models import Source, SourceType, Track, TrackStatus, track_sources
from src.rate_limiter import ServiceRateLimiter, get_adaptive_provider_limiter

logger = logging.getLogger(__name__)

# OAuth scopes required — no client secret needed for PKCE
_SCOPES = (
    "playlist-read-private "
    "playlist-read-collaborative "
    "user-library-read "
    "user-follow-read "
    "user-read-recently-played"
)

# Sentinel spotify_id used for the liked-songs virtual source
_LIKED_SONGS_ID = "__liked_songs__"
_spotify_api_auth_failed = threading.Event()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def spotify_api_auth_failed() -> bool:
    """Whether the latest Spotify API 401 could not be recovered silently."""
    return _spotify_api_auth_failed.is_set()


def clear_spotify_api_auth_failure() -> None:
    """Clear a terminal API-auth state after a successful API call or OAuth flow."""
    _spotify_api_auth_failed.clear()


# One network blip (read timeout, reset) used to fail a whole sync; retry those
# a couple of times with a short backoff before giving up (2026-12-03 soak).
_TRANSIENT_NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    urllib3.exceptions.TimeoutError,
    urllib3.exceptions.ProtocolError,
)
_TRANSIENT_ATTEMPTS = 3
_TRANSIENT_BACKOFF_S = 2.0


class SpotifyScraper:
    """
    Spotify ingestion scraper.

    Args:
        client_id: Spotify application client ID (from .env SPOTIFY_CLIENT_ID).
    """

    def __init__(self, client_id: str) -> None:
        self._client_id = client_id
        self._rate_limiter = ServiceRateLimiter()
        self._provider_limiter = get_adaptive_provider_limiter()
        self._sp: Optional[spotipy.Spotify] = None

    def _observe(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """One rate-limited Spotify call, retrying transient network errors."""
        for attempt in range(1, _TRANSIENT_ATTEMPTS + 1):
            try:
                return self._provider_limiter.observe_call("spotify_api", callback, *args, **kwargs)
            except _TRANSIENT_NETWORK_ERRORS as exc:
                if attempt == _TRANSIENT_ATTEMPTS:
                    raise
                logger.info(
                    "Spotify %s network error (%s); retry %d/%d",
                    getattr(callback, "__name__", "call"), exc, attempt, _TRANSIENT_ATTEMPTS - 1,
                )
                time.sleep(_TRANSIENT_BACKOFF_S * attempt)
        raise AssertionError("unreachable")  # pragma: no cover

    def _spotify_call(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Make one silent token-refresh retry for an otherwise valid-looking 401;
        transient network errors are retried inside ``_observe``."""
        try:
            result = self._observe(callback, *args, **kwargs)
        except spotipy.SpotifyException as exc:
            if getattr(exc, "http_status", None) != 401:
                raise

            logger.warning("Spotify API returned 401; refreshing the token and retrying once.")
            self._sp = None
            if not self._refresh_after_unauthorized():
                _spotify_api_auth_failed.set()
                raise

            retry_callback = getattr(self.sp, callback.__name__)
            try:
                result = self._observe(retry_callback, *args, **kwargs)
            except Exception:
                _spotify_api_auth_failed.set()
                raise
        _spotify_api_auth_failed.clear()
        return result

    @staticmethod
    def _refresh_after_unauthorized() -> bool:
        # Reuse the credential-aware refresher; it writes the bind-mounted cache in place.
        from src.core.tasks import _default_token_refresher

        return bool(_default_token_refresher())

    # ── Spotify client (lazy init) ─────────────────────────────────────────────

    @property
    def sp(self) -> spotipy.Spotify:
        """Return (or lazily create) the authenticated spotipy client.

        Raises RuntimeError if no cached token exists — callers must catch this
        and skip the sync rather than blocking on an interactive OAuth flow.
        """
        if self._sp is None:
            cache_path = os.environ.get("SPOTIFY_TOKEN_CACHE", "/app/spotify_token.json")
            cache_handler = CacheFileHandler(cache_path=cache_path)
            if SPOTIFY_CLIENT_SECRET:
                auth_manager = SpotifyOAuth(
                    client_id=self._client_id,
                    client_secret=SPOTIFY_CLIENT_SECRET,
                    redirect_uri="http://127.0.0.1:8888/callback",
                    scope=_SCOPES,
                    open_browser=False,
                    cache_handler=cache_handler,
                    requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
                )
            else:
                auth_manager = SpotifyPKCE(
                    client_id=self._client_id,
                    redirect_uri="http://127.0.0.1:8888/callback",
                    scope=_SCOPES,
                    open_browser=False,
                    cache_handler=cache_handler,
                    requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
                )
            # If no valid cached token exists, raise instead of blocking for
            # manual OAuth input (which hangs forever in a headless container).
            if auth_manager.validate_token(auth_manager.get_cached_token()) is None:
                raise RuntimeError(
                    f"No valid Spotify token at {cache_path}. "
                    "Run 'python -m src.ingestion.spotify_auth' locally to authenticate, "
                    "then mount the resulting file into the container via "
                    "SPOTIFY_TOKEN_CACHE or the default /app/spotify_token.json volume mount."
                )
            self._sp = spotipy.Spotify(
                auth_manager=auth_manager,
                requests_timeout=SPOTIFY_HTTP_TIMEOUT_SECONDS,
            )
            logger.info("Spotify client initialised (token from %s).", cache_path)
        return self._sp

    # ── Public API ─────────────────────────────────────────────────────────────

    def full_backfill(self, session: Session) -> int:
        """
        Scrape all playlists + liked songs and upsert every track with
        status=pending (unless already downloaded).

        Returns:
            Number of newly inserted tracks.
        """
        logger.info("Starting Spotify full backfill…")
        new_count = 0

        # ── Playlists ──────────────────────────────────────────────────────────
        playlists = self.get_all_playlists()
        logger.info("Found %d playlists.", len(playlists))

        for pl in playlists:
            pl_id = pl["id"]
            pl_name = pl.get("name", pl_id)
            snapshot_id = pl.get("snapshot_id")

            source = self._get_or_create_source(
                session,
                spotify_id=pl_id,
                name=pl_name,
                source_type=SourceType.PLAYLIST.value,
            )

            raw_tracks = self.get_playlist_tracks(pl_id)
            added = self._upsert_tracks(session, raw_tracks, source)
            new_count += added

            self._update_source(session, source, snapshot_id, len(raw_tracks))
            logger.info("Playlist '%s': %d tracks upserted (%d new).", pl_name, len(raw_tracks), added)

        # ── Liked songs ────────────────────────────────────────────────────────
        liked_source = self._get_or_create_source(
            session,
            spotify_id=_LIKED_SONGS_ID,
            name="Liked Songs",
            source_type=SourceType.LIKED.value,
        )

        liked_tracks = self.get_liked_songs()
        added = self._upsert_tracks(session, liked_tracks, liked_source)
        new_count += added

        self._update_source(session, liked_source, snapshot_id=None, track_count=len(liked_tracks))
        logger.info("Liked Songs: %d tracks upserted (%d new).", len(liked_tracks), added)

        # ── Saved albums ───────────────────────────────────────────────────────
        try:
            saved_albums = self.get_saved_albums()
            logger.info("Found %d saved albums.", len(saved_albums))
            for album in saved_albums:
                album_obj = album.get("album", album)
                album_id = album_obj.get("id")
                album_name = album_obj.get("name", album_id)
                album_source = self._get_or_create_source(
                    session,
                    spotify_id=f"album_{album_id}",
                    name=album_name,
                    source_type=SourceType.ALBUM.value,
                )
                raw_tracks = self._album_to_track_items(album_obj)
                added = self._upsert_tracks(session, raw_tracks, album_source)
                new_count += added
                self._update_source(session, album_source, snapshot_id=None, track_count=len(raw_tracks))
                logger.info("Album '%s': %d tracks upserted (%d new).", album_name, len(raw_tracks), added)
        except Exception as exc:
            logger.error("Saved albums ingestion failed (non-fatal): %s", exc)

        # ── Followed artists ───────────────────────────────────────────────────
        try:
            artists = self.get_followed_artists()
            logger.info("Found %d followed artists.", len(artists))
            for artist in artists:
                artist_id = artist.get("id")
                if not artist_id:
                    continue
                artist_name = artist.get("name") or artist_id
                artist_source = self._get_or_create_source(
                    session,
                    spotify_id=f"artist_{artist_id}",
                    name=artist_name,
                    source_type=SourceType.ARTIST.value,
                )
                albums = self.get_artist_albums(artist_id)
                artist_track_count = 0
                for alb in albums:
                    raw_tracks = self._album_to_track_items(alb)
                    added = self._upsert_tracks(session, raw_tracks, artist_source)
                    new_count += added
                    artist_track_count += len(raw_tracks)
                self._update_source(session, artist_source, snapshot_id=None, track_count=artist_track_count)
                logger.info("Artist '%s': %d tracks upserted.", artist_name, artist_track_count)
        except Exception as exc:
            logger.error("Followed artists ingestion failed (non-fatal): %s", exc)

        # ── Listening history ──────────────────────────────────────────────────
        try:
            history_source = self._get_or_create_source(
                session,
                spotify_id="__history__",
                name="Listening History",
                source_type=SourceType.HISTORY.value,
            )
            history_tracks = self.get_recently_played()
            added = self._upsert_tracks(session, history_tracks, history_source)
            new_count += added
            self._update_source(session, history_source, snapshot_id=None, track_count=len(history_tracks))
            logger.info("Listening History: %d tracks upserted (%d new).", len(history_tracks), added)
        except Exception as exc:
            logger.error("Listening history ingestion failed (non-fatal): %s", exc)

        logger.info("Full backfill complete. Total new tracks: %d.", new_count)
        return new_count

    def incremental_sync(self, session: Session) -> int:
        """
        Compare snapshot_ids for each playlist source in the DB.
        Fetch only changed playlists (from stored_track_count offset onward).
        Liked Songs are always re-fetched (no snapshot_id available).

        Returns:
            Number of newly inserted tracks.
        """
        logger.info("Starting Spotify incremental sync…")
        new_count = 0

        # ── Playlists ──────────────────────────────────────────────────────────
        # A2: one bulk Source load; snapshot_ids from /me/playlists are trusted
        # so unchanged playlists cost no per-playlist metadata call.
        sources_by_spotify_id = {
            source.spotify_id: source
            for source in session.query(Source).filter(Source.spotify_id.isnot(None)).all()
        }
        playlist_sources: list[dict[str, Any]] = [
            {
                "id": source.id,
                "spotify_id": source.spotify_id,
                "name": source.name,
                "snapshot_id": source.snapshot_id,
            }
            for source in sources_by_spotify_id.values()
            if source.source_type == SourceType.PLAYLIST.value
        ]
        listed_snapshots: dict[str, Optional[str]] = {}
        # Close the read transaction before any Spotify call (94bf512): the
        # listing can page and back off for minutes. expire_on_commit=False
        # keeps the loaded Sources usable.
        session.commit()

        # Discover playlists added since the last full backfill. Troi creates a
        # new playlist each cycle, and incremental_sync otherwise only visits
        # sources already in the DB, so those tracks were never ingested.
        try:
            current_playlists = self.get_all_playlists()
        except Exception as exc:
            logger.warning("Could not list Spotify playlists for source discovery: %s", exc)
        else:
            known_ids = {s["spotify_id"] for s in playlist_sources}
            for pl in current_playlists:
                pl_id = pl.get("id")
                if not pl_id:
                    continue
                pl_name = pl.get("name") or pl_id
                listed_snapshots[pl_id] = pl.get("snapshot_id")
                source = sources_by_spotify_id.get(pl_id)
                if source is None:
                    source = self._get_or_create_source(
                        session,
                        spotify_id=pl_id,
                        name=pl_name,
                        source_type=SourceType.PLAYLIST.value,
                    )
                    playlist_sources.append({
                        "id": source.id,
                        "spotify_id": pl_id,
                        "name": source.name,
                        "snapshot_id": None,
                    })
                elif source.name != pl_name:
                    # Troi renames playlists in place (same ID, new week in the title).
                    source.name = pl_name
                known_ids.add(pl_id)
            session.commit()

        for source_info in playlist_sources:
            pl_id = source_info["spotify_id"]
            source_name = source_info["name"]
            previous_snapshot = source_info["snapshot_id"]

            current_snapshot = listed_snapshots.get(pl_id)
            if not current_snapshot:
                # Not in the listing (or no snapshot there): 1 lightweight call.
                try:
                    pl_meta = self._get_playlist_meta(pl_id)
                except Exception as exc:
                    logger.warning("Could not fetch metadata for playlist %s: %s", pl_id, exc)
                    continue
                current_snapshot = pl_meta.get("snapshot_id")

            if current_snapshot and current_snapshot == previous_snapshot:
                logger.debug("Playlist '%s' unchanged (snapshot_id match). Skipping.", source_name)
                continue

            # Snapshot changed — fetch all tracks (re-fetch entire playlist)
            # Using snapshot_id change detection with full fetch avoids offset bugs.
            # De-duplication in _upsert_tracks() prevents duplicate inserts.
            logger.info(
                "Playlist '%s' changed (snapshot %s != %s). Re-fetching all tracks for de-duplication.",
                source_name,
                current_snapshot[:8] if current_snapshot else "none",
                (previous_snapshot[:8] if previous_snapshot else "none"),
            )

            new_raw_tracks = self.get_playlist_tracks(pl_id, offset=0)
            source = session.get(Source, source_info["id"])
            if source is None:
                logger.warning("Playlist source %s disappeared before update; skipping.", pl_id)
                session.rollback()
                continue

            added = self._upsert_tracks(session, new_raw_tracks, source)
            new_count += added

            # Update snapshot_id and track_count to current total
            self._update_source(session, source, current_snapshot, len(new_raw_tracks))
            session.commit()
            logger.info(
                "Playlist '%s': %d tracks upserted (%d new).", source.name, len(new_raw_tracks), added
            )

        # ── Liked Songs — always re-fetch ──────────────────────────────────────
        liked_source_info = (
            session.query(Source)
            .filter(Source.spotify_id == _LIKED_SONGS_ID)
            .first()
        )
        liked_source_id = liked_source_info.id if liked_source_info is not None else None
        session.commit()

        liked_tracks = self.get_liked_songs()

        if liked_source_id is None:
            liked_source = self._get_or_create_source(
                session,
                spotify_id=_LIKED_SONGS_ID,
                name="Liked Songs",
                source_type=SourceType.LIKED.value,
            )
        else:
            existing_liked = session.get(Source, liked_source_id)
            if existing_liked is not None:
                liked_source = existing_liked
            else:
                liked_source = self._get_or_create_source(
                    session,
                    spotify_id=_LIKED_SONGS_ID,
                    name="Liked Songs",
                    source_type=SourceType.LIKED.value,
                )

        added = self._upsert_tracks(session, liked_tracks, liked_source)
        new_count += added
        self._update_source(session, liked_source, snapshot_id=None, track_count=len(liked_tracks))
        session.commit()
        logger.info("Liked Songs: %d new tracks added.", added)

        logger.info("Incremental sync complete. Total new tracks: %d.", new_count)
        return new_count

    # ── Targeted syncs (callable from scheduler / on-demand) ───────────────────

    def saved_albums_sync(self, session: Session) -> int:
        """Pull every Spotify Saved Album and upsert all its tracks. Returns new-track count.

        Each album becomes a Source(source_type='album'); tracks are linked via
        track_sources. Idempotent: re-running just adds whatever wasn't seen before.
        """
        new_count = 0
        try:
            saved_albums = self.get_saved_albums()
        except Exception as exc:
            logger.error("Saved-albums sync failed at fetch: %s", exc)
            return 0

        logger.info("saved_albums_sync: %d saved albums on Spotify", len(saved_albums))
        for album in saved_albums:
            album_obj = album.get("album", album)
            album_id = album_obj.get("id")
            if not album_id:
                continue
            album_name = album_obj.get("name", album_id)
            album_source = self._get_or_create_source(
                session,
                spotify_id=f"album_{album_id}",
                name=album_name,
                source_type=SourceType.ALBUM.value,
            )
            try:
                raw_tracks = self._album_to_track_items(album_obj)
                added = self._upsert_tracks(session, raw_tracks, album_source)
                new_count += added
                self._update_source(session, album_source, snapshot_id=None, track_count=len(raw_tracks))
                if added:
                    logger.info("saved_albums_sync: '%s' +%d new tracks", album_name, added)
            except Exception as exc:
                logger.warning("saved_albums_sync: album '%s' failed: %s", album_name, exc)

        logger.info("saved_albums_sync complete: %d new tracks", new_count)
        return new_count

    def followed_artists_sync(self, session: Session) -> int:
        """Pull every followed artist's full discography and upsert all tracks.

        Heaviest sync — one Spotify call per artist + one per album. Run weekly.
        Each artist becomes a Source(source_type='artist'); de-duplication via
        spotify_uri uniqueness on tracks.
        """
        new_count = 0
        try:
            artists = self.get_followed_artists()
        except Exception as exc:
            logger.error("Followed-artists sync failed at fetch: %s", exc)
            return 0

        logger.info("followed_artists_sync: %d followed artists", len(artists))
        for artist in artists:
            artist_id = artist.get("id")
            if not artist_id:
                continue
            artist_name = artist.get("name", artist_id)
            try:
                added = self.expand_artist_discography(session, artist_id, artist_name)
                new_count += added
            except Exception as exc:
                logger.warning("followed_artists_sync: artist '%s' failed: %s", artist_name, exc)

        logger.info("followed_artists_sync complete: %d new tracks", new_count)
        return new_count

    def expand_artist_discography(
        self,
        session: Session,
        artist_id: str,
        artist_name: Optional[str] = None,
        album_type: str = "album,single",
        max_albums: Optional[int] = None,
    ) -> int:
        """Pull every album for *artist_id* and upsert all tracks. Returns new-track count.

        Used by both followed_artists_sync (every followed artist) and the
        per-LB-track discography expansion (ad-hoc when LB recommends a new artist).
        Idempotent: existing tracks via spotify_uri unique constraint.

        Args:
            album_type: Default "album,single" preserves prior behaviour.
                        Pass "album,single,appears_on" for full firehose
                        (used by liked_artists_expand to also pull guest features).
            max_albums: Optional cap on deduplicated albums processed per call.
        """
        artist_source = self._get_or_create_source(
            session,
            spotify_id=f"artist_{artist_id}",
            name=artist_name or artist_id,
            source_type=SourceType.ARTIST.value,
        )
        try:
            albums = self.get_artist_albums(artist_id, album_type=album_type)
        except Exception as exc:
            logger.warning("expand_artist_discography: get_artist_albums(%s) failed: %s", artist_id, exc)
            return 0

        new_count = 0
        artist_track_count = 0
        seen_album_ids: set[str] = set()
        processed_albums = 0
        for alb in albums:
            album_id = alb.get("id")
            if album_id is not None:
                if album_id in seen_album_ids:
                    continue
                seen_album_ids.add(album_id)
            if max_albums is not None and processed_albums >= max_albums:
                break
            processed_albums += 1
            try:
                raw_tracks = self._album_to_track_items(alb)
                added = self._upsert_tracks(session, raw_tracks, artist_source)
                new_count += added
                artist_track_count += len(raw_tracks)
            except Exception as exc:
                logger.debug("expand_artist_discography: album skipped: %s", exc)

        self._update_source(session, artist_source, snapshot_id=None, track_count=artist_track_count)
        if new_count:
            logger.info(
                "expand_artist_discography '%s': %d albums, %d tracks (%d new)",
                artist_name or artist_id, processed_albums, artist_track_count, new_count,
            )
        return new_count

    def liked_artists_expand(
        self,
        session: Session,
        batch_size: int = 50,
        album_type: str = "album,single,appears_on",
    ) -> dict:
        """LIKED_ARTISTS_EXPAND_V1: discography-expand artists from Liked Songs + Saved Albums.

        Picks up to *batch_size* distinct artist Spotify IDs that appear on tracks
        linked to a 'liked' or 'album' source, but DON'T already have an artist
        source row. For each, calls expand_artist_discography with appears_on
        included so guest features land too. Idempotent and bounded — designed
        to run daily and chip away at the long tail.

        Args:
            batch_size: How many artists to expand per call. ~50/day @ 5min/artist
                        ≈ 4-5h wall time, leaves API headroom for everything else.
            album_type: "album,single,appears_on" (default firehose) or override.

        Returns:
            {"artists_expanded": N, "new_tracks": M, "remaining": K}
        """
        from sqlalchemy import text  # local import: avoid top-level dep churn

        # Find candidate artist IDs: appear on liked/album tracks, no artist source yet.
        # Strategy: read tracks.spotify_id for everything in liked/album sources,
        # batch-fetch via /tracks endpoint, extract artists[].id, dedupe, filter
        # against existing artist sources.
        sql = text("""
            SELECT t.spotify_id
            FROM tracks t
            JOIN track_sources ts ON ts.track_id = t.id
            JOIN sources s ON s.id = ts.source_id
            WHERE s.source_type IN ('liked', 'album')
              AND t.spotify_id IS NOT NULL
            GROUP BY t.spotify_id
            ORDER BY MIN(t.id)
        """)
        track_spotify_ids = [row[0] for row in session.execute(sql).fetchall()]

        if not track_spotify_ids:
            logger.info("liked_artists_expand: no liked/album tracks found")
            return {"artists_expanded": 0, "new_tracks": 0, "remaining": 0}

        # Existing artist source IDs (so we can skip already-expanded)
        existing_sql = text("""
            SELECT spotify_id FROM sources WHERE source_type='artist'
        """)
        existing_artist_sources = {row[0] for row in session.execute(existing_sql).fetchall()}

        # Pull artist IDs from track metadata via /tracks (50 per call)
        candidate_artists: dict[str, str] = {}  # id -> name
        attempt = 0
        for i in range(0, len(track_spotify_ids), 50):
            # A2: enough candidates for this batch (x2 headroom) — stop paying
            # for /tracks calls; "remaining" becomes a lower bound.
            if len(candidate_artists) >= batch_size * 2:
                break
            chunk = track_spotify_ids[i:i+50]
            try:
                tracks_resp = self._spotify_call(self.sp.tracks, chunk)
                self._rate_limiter.record_success("spotify")
            except spotipy.SpotifyException as exc:
                if exc.http_status == 429:
                    retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                    self._rate_limiter.record_failure("spotify")
                    self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                    attempt += 1
                    if attempt >= 5:
                        raise SpotifyRateLimitError() from exc
                    continue
                logger.warning("liked_artists_expand: /tracks chunk %d failed: %s", i // 50, exc)
                continue
            for tr in tracks_resp.get("tracks") or []:
                if not tr:
                    continue
                for art in tr.get("artists") or []:
                    aid = art.get("id")
                    aname = art.get("name") or aid
                    if aid and f"artist_{aid}" not in existing_artist_sources:
                        candidate_artists.setdefault(aid, aname)

        total_candidates = len(candidate_artists)
        logger.info(
            "liked_artists_expand: %d distinct unexpanded artists found (album_type=%s, batch=%d)",
            total_candidates, album_type, batch_size,
        )
        if not candidate_artists:
            return {"artists_expanded": 0, "new_tracks": 0, "remaining": 0}

        # Take batch_size artists, sorted alphabetically by name for determinism
        # (so retries / restarts hit the same ones)
        sorted_artists = sorted(candidate_artists.items(), key=lambda kv: (kv[1] or "").lower())
        batch = sorted_artists[:batch_size]

        new_total = 0
        for aid, aname in batch:
            try:
                added = self.expand_artist_discography(
                    session, aid, artist_name=aname, album_type=album_type,
                )
                new_total += added
                if added:
                    logger.info(
                        "liked_artists_expand: '%s' (%s) +%d new tracks",
                        aname, aid, added,
                    )
                # Commit per-artist so a mid-batch failure doesn't lose progress
                session.commit()
            except Exception as exc:
                logger.warning(
                    "liked_artists_expand: artist '%s' (%s) failed: %s",
                    aname, aid, exc,
                )
                session.rollback()

        remaining = total_candidates - len(batch)
        logger.info(
            "liked_artists_expand complete: %d artists processed, %d new tracks, %d remaining",
            len(batch), new_total, remaining,
        )
        return {
            "artists_expanded": len(batch),
            "new_tracks": new_total,
            "remaining": remaining,
        }

    # ── Spotify API helpers ────────────────────────────────────────────────────

    def get_all_playlists(self) -> list[dict]:
        """
        Fetch all playlists for the current user via /me/playlists (50/page).

        Returns:
            List of raw playlist dicts from the Spotify API.
        """
        playlists: list[dict] = []
        limit = 50
        offset = 0

        while True:
            attempt = 0
            while True:
                try:
                    result = self._spotify_call(self.sp.current_user_playlists, limit=limit, offset=offset)
                    self._rate_limiter.record_success("spotify")
                    break
                except spotipy.SpotifyException as exc:
                    if exc.http_status == 429:
                        retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                        self._rate_limiter.record_failure("spotify")
                        self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                        attempt += 1
                        if attempt >= 5:
                            raise SpotifyRateLimitError() from exc
                    else:
                        raise

            items = result.get("items") or []
            playlists.extend(items)

            if result.get("next") is None:
                break
            offset += limit

        return playlists

    def get_playlist_tracks(self, playlist_id: str, offset: int = 0) -> list[dict]:
        """
        Fetch all tracks for a playlist via /playlists/{id}/tracks (100/page).

        Args:
            playlist_id: Spotify playlist ID.
            offset:      Starting offset (used for incremental sync).

        Returns:
            List of raw playlist-track item dicts from the Spotify API.
        """
        tracks: list[dict] = []
        limit = 100
        current_offset = offset

        while True:
            attempt = 0
            while True:
                try:
                    result = self._spotify_call(self.sp.playlist_tracks,
                        playlist_id,
                        limit=limit,
                        offset=current_offset,
                    )
                    self._rate_limiter.record_success("spotify")
                    break
                except spotipy.SpotifyException as exc:
                    if exc.http_status == 429:
                        retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                        self._rate_limiter.record_failure("spotify")
                        self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                        attempt += 1
                        if attempt >= 5:
                            raise SpotifyRateLimitError() from exc
                    else:
                        raise

            items = result.get("items") or []
            tracks.extend(items)

            if result.get("next") is None:
                break
            current_offset += limit

        return tracks

    def get_liked_songs(self) -> list[dict]:
        """
        Fetch all liked songs via /me/tracks (50/page).

        Returns:
            List of raw saved-track item dicts from the Spotify API.
        """
        tracks: list[dict] = []
        limit = 50
        offset = 0

        while True:
            attempt = 0
            while True:
                try:
                    result = self._spotify_call(self.sp.current_user_saved_tracks, limit=limit, offset=offset)
                    self._rate_limiter.record_success("spotify")
                    break
                except spotipy.SpotifyException as exc:
                    if exc.http_status == 429:
                        retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                        self._rate_limiter.record_failure("spotify")
                        self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                        attempt += 1
                        if attempt >= 5:
                            raise SpotifyRateLimitError() from exc
                    else:
                        raise

            items = result.get("items") or []
            tracks.extend(items)

            if result.get("next") is None:
                break
            offset += limit

        return tracks

    def get_saved_albums(self) -> list[dict]:
        """Fetch all saved albums via /me/albums (50/page)."""
        albums: list[dict] = []
        limit = 50
        offset = 0
        while True:
            attempt = 0
            while True:
                try:
                    result = self._spotify_call(self.sp.current_user_saved_albums, limit=limit, offset=offset)
                    self._rate_limiter.record_success("spotify")
                    break
                except spotipy.SpotifyException as exc:
                    if exc.http_status == 429:
                        retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                        self._rate_limiter.record_failure("spotify")
                        self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                        attempt += 1
                        if attempt >= 5:
                            raise SpotifyRateLimitError() from exc
                    else:
                        raise
            items = result.get("items") or []
            albums.extend(items)
            if result.get("next") is None:
                break
            offset += limit
        return albums

    def get_followed_artists(self) -> list[dict]:
        """Fetch all followed artists via /me/following?type=artist."""
        artists: list[dict] = []
        after: Optional[str] = None
        limit = 50
        while True:
            attempt = 0
            while True:
                try:
                    result = self._spotify_call(self.sp.current_user_followed_artists, limit=limit, after=after)
                    self._rate_limiter.record_success("spotify")
                    break
                except spotipy.SpotifyException as exc:
                    if exc.http_status == 429:
                        retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                        self._rate_limiter.record_failure("spotify")
                        self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                        attempt += 1
                        if attempt >= 5:
                            raise SpotifyRateLimitError() from exc
                    else:
                        raise
            artists_page = result.get("artists", {})
            items = artists_page.get("items") or []
            artists.extend(items)
            cursors = artists_page.get("cursors") or {}
            after = cursors.get("after")
            if not after:
                break
        return artists

    def get_artist_albums(self, artist_id: str, album_type: str = "album,single") -> list[dict]:
        """Fetch all albums for an artist via /artists/{id}/albums.

        Args:
            artist_id:  Spotify artist ID.
            album_type: Comma-separated subset of {album,single,appears_on,compilation}.
                        Default "album,single" — own-discography only.
                        Pass "album,single,appears_on" for full firehose
                        (used by liked_artists_expand).
        """
        albums: list[dict] = []
        limit = 50
        offset = 0
        while True:
            attempt = 0
            while True:
                try:
                    result = self._spotify_call(self.sp.artist_albums,
                        artist_id,
                        album_type=album_type,
                        limit=limit,
                        offset=offset,
                    )
                    self._rate_limiter.record_success("spotify")
                    break
                except spotipy.SpotifyException as exc:
                    if exc.http_status == 429:
                        retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                        self._rate_limiter.record_failure("spotify")
                        self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                        attempt += 1
                        if attempt >= 5:
                            raise SpotifyRateLimitError() from exc
                    else:
                        raise
            items = result.get("items") or []
            # Fetch full album objects (artist_albums returns simplified)
            for alb in items:
                try:
                    full_album = self._spotify_call(self.sp.album, alb["id"])
                    albums.append(full_album)
                    self._rate_limiter.record_success("spotify")
                except Exception as exc:
                    logger.warning("Could not fetch full album %s: %s", alb.get("id"), exc)
            if result.get("next") is None:
                break
            offset += limit
        return albums

    def get_recently_played(self) -> list[dict]:
        """Fetch recently played tracks via /me/player/recently_played (50 max)."""
        attempt = 0
        while True:
            try:
                result = self._spotify_call(self.sp.current_user_recently_played, limit=50)
                self._rate_limiter.record_success("spotify")
                break
            except spotipy.SpotifyException as exc:
                if exc.http_status == 429:
                    retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                    self._rate_limiter.record_failure("spotify")
                    self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                    attempt += 1
                    if attempt >= 5:
                        raise SpotifyRateLimitError() from exc
                else:
                    raise
        # recently_played items have the same track structure as liked songs
        return result.get("items") or []

    def _album_to_track_items(self, album: dict) -> list[dict]:
        """
        Convert a full Spotify album object into a list of track items
        compatible with _upsert_tracks (same shape as playlist/liked track items).
        """
        items = []
        tracks = album.get("tracks", {}).get("items") or []
        for track in tracks:
            if not track or not track.get("id"):
                continue
            # Inject album info into the track so _extract_track_data works
            track_with_album = dict(track)
            track_with_album["album"] = album
            items.append({"track": track_with_album})
        return items

    # ── Metadata extraction ────────────────────────────────────────────────────

    def _extract_track_data(self, item: dict) -> Optional[dict]:
        """
        Extract normalised track metadata from a raw Spotify playlist/saved-track item.

        Handles both playlist track items (item["track"]) and saved track items
        (item["track"] is the same structure for /me/tracks).

        Returns:
            Dict with all track fields, or None if the item has no valid track
            (e.g. local files, null entries).
        """
        track = item.get("track")
        if not track or track.get("id") is None:
            # Local files or null entries — skip
            return None

        album = track.get("album") or {}
        artists = track.get("artists") or []

        # Primary artist name
        artist = artists[0]["name"] if artists else "Unknown Artist"

        # Album artist per PRD §7.3.1
        album_artist = self._album_artist_rule(album, artist)

        # Year: take first 4 chars of release_date (e.g. "2021-06-18" → "2021")
        release_date = album.get("release_date") or ""
        year = release_date[:4] if release_date else None

        # Cover art: largest image from album images list
        images = album.get("images") or []
        cover_art_url: Optional[str] = None
        if images:
            # Spotify returns images sorted largest-first
            cover_art_url = images[0].get("url")

        # ISRC from external_ids
        external_ids = track.get("external_ids") or {}
        isrc = external_ids.get("isrc")

        # Disc number (defaults to 1 in Spotify API; store as-is)
        disc_number = track.get("disc_number")

        return {
            "spotify_uri":      track["uri"],
            "spotify_id":       track["id"],
            "spotify_album_id": album.get("id"),
            "isrc":             isrc,
            "title":            track.get("name", "Unknown Title"),
            "artist":           artist,
            "album_artist":     album_artist,
            "album":            album.get("name"),
            "year":             year,
            "track_number":     track.get("track_number"),
            "disc_number":      disc_number,
            "duration_ms":      track.get("duration_ms"),
            "cover_art_url":    cover_art_url,
        }

    def _album_artist_rule(self, album: dict, artist: str) -> str:
        """
        PRD §7.3.1: Return "Various Artists" only for compilation albums.
        Otherwise return the primary artist name.

        Args:
            album:  Raw Spotify album dict.
            artist: Primary artist name already extracted from track.artists[0].

        Returns:
            "Various Artists" if album_type == "compilation", else artist.
        """
        album_type = (album.get("album_type") or "").lower()
        if album_type == "compilation":
            return "Various Artists"
        return artist

    # ── DB helpers ─────────────────────────────────────────────────────────────

    def _get_or_create_source(
        self,
        session: Session,
        spotify_id: str,
        name: str,
        source_type: str,
    ) -> Source:
        """Return existing Source or create a new one."""
        source = session.query(Source).filter(Source.spotify_id == spotify_id).first()
        if source is None:
            source = Source(
                spotify_id=spotify_id,
                name=name,
                source_type=source_type,
                track_count=0,
            )
            session.add(source)
            session.flush()  # get source.id without committing
            logger.debug("Created new source: %s (%s)", name, spotify_id)
        return source

    def _upsert_tracks(
        self,
        session: Session,
        raw_items: list[dict],
        source: Source,
    ) -> int:
        """
        Upsert tracks from raw Spotify API items into the DB.

        Rules:
          - If track does not exist: insert with status=pending.
          - If track exists with status=downloaded: leave status unchanged (7.7).
          - If track exists with any other status: update metadata, keep status.
          - Always link track to source via track_sources.

        Returns:
            Number of newly inserted tracks.
        """
        new_count = 0
        parsed_items: list[dict] = []
        seen_uris: set[str] = set()

        for item in raw_items:
            data = self._extract_track_data(item)
            if data is None:
                continue  # skip local files / null entries

            spotify_uri = data["spotify_uri"]
            if spotify_uri in seen_uris:
                continue
            seen_uris.add(spotify_uri)
            parsed_items.append(data)

        if not parsed_items:
            return 0

        def _chunks(values: list[str] | list[int], size: int = 1000):
            for idx in range(0, len(values), size):
                yield values[idx:idx + size]

        uris = [data["spotify_uri"] for data in parsed_items]
        existing_by_uri: dict[str, Track] = {}
        for chunk in _chunks(uris):
            rows = session.execute(
                select(Track).where(Track.spotify_uri.in_(chunk))
            ).scalars()
            existing_by_uri.update({track.spotify_uri: track for track in rows})

        if source.id is None:
            session.flush()

        existing_ids = [track.id for track in existing_by_uri.values() if track.id is not None]
        linked_track_ids: set[int] = set()
        for chunk in _chunks(existing_ids):
            linked_track_ids.update(
                session.execute(
                    select(track_sources.c.track_id).where(
                        track_sources.c.source_id == source.id,
                        track_sources.c.track_id.in_(chunk),
                    )
                ).scalars()
            )

        links_to_add: list[dict[str, int]] = []
        new_tracks: list[Track] = []

        for data in parsed_items:
            spotify_uri = data["spotify_uri"]
            existing = existing_by_uri.get(spotify_uri)

            if existing is None:
                # New track — insert with status=pending
                track = Track(
                    spotify_uri=spotify_uri,
                    spotify_id=data["spotify_id"],
                    spotify_album_id=data["spotify_album_id"],
                    isrc=data["isrc"],
                    title=data["title"],
                    artist=data["artist"],
                    album_artist=data["album_artist"],
                    album=data["album"],
                    year=data["year"],
                    track_number=data["track_number"],
                    disc_number=data["disc_number"],
                    duration_ms=data["duration_ms"],
                    cover_art_url=data["cover_art_url"],
                    status=TrackStatus.PENDING.value,
                )
                session.add(track)
                new_tracks.append(track)
                existing_by_uri[spotify_uri] = track
                new_count += 1
                logger.debug("Inserted new track: %s — %s", data["artist"], data["title"])
            else:
                # Existing track — update metadata but NEVER reset downloaded → pending (7.7)
                existing.spotify_id = data["spotify_id"]
                existing.spotify_album_id = data["spotify_album_id"]
                existing.isrc = data["isrc"] or existing.isrc
                existing.title = data["title"]
                existing.artist = data["artist"]
                existing.album_artist = data["album_artist"]
                existing.album = data["album"]
                existing.year = data["year"]
                existing.track_number = data["track_number"]
                existing.disc_number = data["disc_number"]
                existing.duration_ms = data["duration_ms"]
                existing.cover_art_url = data["cover_art_url"] or existing.cover_art_url
                # status is intentionally NOT touched here
                track = existing

        if new_tracks:
            session.flush()

        for data in parsed_items:
            track = existing_by_uri[data["spotify_uri"]]
            # Link track ↔ source (idempotent — skip if already linked)
            if track.id is not None and track.id not in linked_track_ids:
                links_to_add.append({"track_id": track.id, "source_id": source.id})
                linked_track_ids.add(track.id)

        if links_to_add:
            session.execute(track_sources.insert(), links_to_add)

        return new_count

    def _update_source(
        self,
        session: Session,
        source: Source,
        snapshot_id: Optional[str],
        track_count: int,
    ) -> None:
        """
        Update snapshot_id, track_count, and last_scraped_at on a Source.

        snapshot_id is only updated when a non-None value is provided
        (liked songs have no snapshot_id).
        """
        if snapshot_id is not None:
            source.snapshot_id = snapshot_id
        source.track_count = track_count
        source.last_scraped_at = _utcnow()
        session.flush()

    def _get_playlist_meta(self, playlist_id: str) -> dict:
        """
        Fetch lightweight playlist metadata (name + snapshot_id only).
        Used by incremental_sync to check for changes with a single API call.
        """
        attempt = 0
        while True:
            try:
                result = self._spotify_call(self.sp.playlist,
                    playlist_id,
                    fields="id,name,snapshot_id",
                )
                self._rate_limiter.record_success("spotify")
                return result
            except spotipy.SpotifyException as exc:
                if exc.http_status == 429:
                    retry_after = float(exc.headers.get("Retry-After", 0)) if exc.headers else 0
                    self._rate_limiter.record_failure("spotify")
                    self._rate_limiter.wait("spotify", attempt, retry_after=retry_after)
                    attempt += 1
                    if attempt >= 5:
                        raise SpotifyRateLimitError() from exc
                else:
                    raise
