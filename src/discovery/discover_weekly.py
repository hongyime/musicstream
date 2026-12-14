"""discovery/discover_weekly.py — ListenBrainz weekly-playlist discovery.

SPEC.md §W3 T21–T23. Fetches the user's troi-generated weekly playlists
(Weekly Jams / Weekly Exploration) from the ListenBrainz playlist API,
resolves every entry against the local library (MusicBrainz recording MBID
first, then artist+title+duration±5s fuzzy), auto-queues missing tracks
through the normal 5-tier downloader, and exports each resolved playlist as
a portable .m3u (§W3 T15/V8).

This is what Navidrome's LB plugin cannot do: it only resolves in-library
tracks, while we ACQUIRE the missing ones.
"""

from __future__ import annotations

import logging
import os
import re
import unicodedata
from datetime import date
from typing import Any, Optional

import requests
from sqlalchemy.orm import Session

from src.discovery.listenbrainz import (
    CHALLENGE_BACKOFF_S,
    LB_REQUEST_EXCEPTIONS,
    is_browser_challenge,
    make_lb_session,
)
from src.models import Track, TrackStatus
from src.rate_limiter import ServiceRateLimiter, get_adaptive_provider_limiter

logger = logging.getLogger(__name__)

_LB_BASE = "https://api.listenbrainz.org"
_MBID_URI_RE = re.compile(r"musicbrainz\.org/recording/([0-9a-f-]{36})", re.I)

WEEKLY_KINDS = {
    "daily jams": "daily_jams",
    "weekly jams": "weekly_jams",
    "weekly exploration": "weekly_exploration",
    "weekly discovery": "weekly_exploration",  # older troi naming
}

# Troi also publishes Daily Jams into Spotify; treat it as a discovery kind.
SPOTIFY_WEEKLY_KINDS = {**WEEKLY_KINDS, "daily jams": "daily_jams"}

_DATE_PATTERNS = (
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"),
    re.compile(r"\b(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})\b"),
)
_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}

DURATION_TOLERANCE_MS = 5000

# (normalized title, normalized artist) -> downloaded, unblocked tracks
DownloadedLookup = dict[tuple[str, str], list[Track]]


def _playlist_date(title: str) -> date:
    """Parse the date troi puts in playlist titles; oldest fallback sorts last."""
    for pattern in _DATE_PATTERNS:
        match = pattern.search(title or "")
        if not match:
            continue
        groups = match.groups()
        try:
            if len(groups) == 3 and groups[0].isdigit() and len(groups[0]) == 4:
                return date(int(groups[0]), int(groups[1]), int(groups[2]))
            day, month, year = groups
            month_number = _MONTHS.get(month.lower())
            if month_number:
                return date(int(year), month_number, int(day))
        except ValueError:
            continue
    return date.min


def _norm(s: str) -> str:
    """Casefold + strip accents/punctuation for fuzzy matching."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


class DiscoverWeekly:
    """Fetch → resolve → queue → export pipeline for LB weekly playlists."""

    def __init__(
        self,
        token: Optional[str] = None,
        username: Optional[str] = None,
        rate_limiter: Optional[ServiceRateLimiter] = None,
        http_session: Optional[requests.Session] = None,
        spotify_scraper: Optional[Any] = None,
    ) -> None:
        self._token = token or os.environ.get("LISTENBRAINZ_TOKEN", "")
        self._username = username or os.environ.get("LISTENBRAINZ_USERNAME", "")
        self._rl = rate_limiter or ServiceRateLimiter()
        self._provider_limiter = get_adaptive_provider_limiter()
        self._http = http_session or make_lb_session()
        self._spotify_scraper = spotify_scraper
        if self._token:
            self._http.headers.update({"Authorization": f"Token {self._token}"})

    # ── Public API ────────────────────────────────────────────────────────────

    def run(self, session: Session) -> dict:
        """Process all available weekly playlists. Returns a summary dict."""
        if not self._username:
            raise RuntimeError("LISTENBRAINZ_USERNAME is not set")

        playlists = self.find_weekly_playlists()
        results = []
        m3u_paths = []
        # One normalized index of the downloaded library for the whole run;
        # every playlist (LB and Spotify) matches against it.
        downloaded_lookup = self._downloaded_lookup(session)

        for meta in playlists:
            summary = self.process_playlist(session, meta, downloaded_lookup)
            results.append(summary)
            if summary.get("m3u_path"):
                m3u_paths.append(summary["m3u_path"])

        for meta in self.find_spotify_playlists():
            try:
                summary = self.process_spotify_playlist(session, meta, downloaded_lookup)
            except Exception as exc:
                logger.warning(
                    "Spotify discovery playlist %r failed: %s", meta.get("title"), exc
                )
                continue
            results.append(summary)
            if summary.get("m3u_path"):
                m3u_paths.append(summary["m3u_path"])

        session.commit()
        return {"playlists": results, "m3u_paths": m3u_paths}

    # ── Playlist discovery ────────────────────────────────────────────────────

    def find_weekly_playlists(self) -> list[dict]:
        """Return metadata for the latest weekly-jams/exploration playlists.

        troi-bot delivers to TWO feeds: the user's own playlist list AND the
        'Created for You' feed (/playlists/createdfor). Scan both, newest-first,
        dedupe by kind.
        """
        feeds = [
            f"{_LB_BASE}/1/user/{self._username}/playlists",
            f"{_LB_BASE}/1/user/{self._username}/playlists/createdfor",
        ]

        # Newest dated title per kind wins regardless of API order; undated
        # titles parse to date.min, and ties keep the first one seen.
        found: dict[str, tuple[date, dict]] = {}
        for feed_url in feeds:
            resp = self._get(feed_url)
            items = resp.get("playlists") or (resp.get("payload") or {}).get("playlists") or []
            for item in items:
                title = (item.get("playlist") or {}).get("title") or item.get("title") or ""
                matched_kind = self._match_weekly(title)
                if not matched_kind:
                    continue
                mbid = self._mbid_from_identifier(
                    item.get("identifier")
                    or item.get("mbid")
                    or (item.get("playlist") or {}).get("identifier")
                    or ""
                )
                if not mbid:
                    continue
                when = _playlist_date(title)
                current = found.get(matched_kind)
                if current is not None and when <= current[0]:
                    continue
                found[matched_kind] = (when, {
                    "kind": matched_kind,
                    "title": title,
                    "mbid": mbid,
                    "feed": "createdfor" if "createdfor" in feed_url else "own",
                })

        out = [m for _when, m in sorted(found.values(), key=lambda item: item[0], reverse=True)]
        logger.info("Found %d weekly playlist(s): %s", len(out), [p["title"] for p in out])
        return out

    def fetch_jspf(self, playlist_mbid: str) -> dict:
        url = f"{_LB_BASE}/1/playlist/{playlist_mbid}"
        resp = self._get(url)
        return resp.get("playlist", {})

    # ── Spotify-backed discovery ───────────────────────────────────────────────

    def _spotify(self) -> Optional[Any]:
        if self._spotify_scraper is not None:
            return self._spotify_scraper
        client_id = os.environ.get("SPOTIFY_CLIENT_ID", "")
        if not client_id:
            return None
        from src.ingestion.scraper import SpotifyScraper
        return SpotifyScraper(client_id)

    def find_spotify_playlists(self) -> list[dict]:
        """Latest troi weekly/daily discovery playlist per kind from Spotify."""
        scraper = self._spotify()
        if scraper is None:
            return []
        try:
            playlists = scraper.get_all_playlists()
        except Exception as exc:
            logger.warning("Spotify weekly playlist discovery skipped: %s", exc)
            return []

        found: dict[str, tuple[date, dict]] = {}
        for pl in playlists or []:
            title = pl.get("name") or ""
            low = title.lower()
            kind = next(
                (k for needle, k in SPOTIFY_WEEKLY_KINDS.items() if needle in low), None
            )
            if not kind or not pl.get("id"):
                continue
            meta = {
                "kind": kind,
                "title": title,
                "spotify_id": pl["id"],
                "source": "spotify",
            }
            when = _playlist_date(title)
            current = found.get(kind)
            if current is None or when > current[0]:
                found[kind] = (when, meta)

        out = [m for _when, m in sorted(found.values(), key=lambda item: item[0], reverse=True)]
        logger.info(
            "Found %d Spotify discovery playlist(s): %s",
            len(out), [p["title"] for p in out],
        )
        return out

    def process_spotify_playlist(
        self,
        session: Session,
        meta: dict,
        downloaded_lookup: Optional[DownloadedLookup] = None,
    ) -> dict:
        """Scrape a Spotify discovery playlist and export its on-disk members."""
        scraper = self._spotify()
        empty = {
            "name": meta.get("title"), "entries": 0, "resolved_local": 0,
            "queued_missing": 0, "unresolved": 0, "m3u_path": None,
        }
        if scraper is None:
            return empty

        from src.models import SourceType
        pl_id = meta["spotify_id"]
        source = scraper._get_or_create_source(
            session, pl_id, meta["title"], SourceType.PLAYLIST.value,
        )
        raw = scraper.get_playlist_tracks(pl_id)
        scraper._upsert_tracks(session, raw, source)
        scraper._update_source(session, source, None, len(raw))

        if downloaded_lookup is None:
            downloaded_lookup = self._downloaded_lookup(session)
        resolved_members = []
        for item in raw:
            data = scraper._extract_track_data(item)
            if not data:
                continue
            local = self._resolve_local(
                session, "", data["title"], data["artist"], data["duration_ms"],
                downloaded_lookup,
            )
            if local is not None:
                resolved_members.append((local, item))

        m3u_path = None
        members_on_disk = [
            (t.file_path, t.artist, t.title, t.duration_ms)
            for t, _entry in resolved_members
            if t.file_path and t.status == TrackStatus.DOWNLOADED.value
        ]
        if members_on_disk:
            from src.discovery.m3u_export import export_playlist
            out = export_playlist(meta["title"], members_on_disk)
            m3u_path = str(out) if out else None

        summary = {
            "name": meta["title"],
            "entries": len(raw),
            "resolved_local": len(resolved_members),
            "queued_missing": max(0, len(raw) - len(resolved_members)),
            "unresolved": 0,
            "m3u_path": m3u_path,
        }
        logger.info("[DISCOVER_WEEKLY] %s", summary)
        return summary

    # ── Core pipeline ─────────────────────────────────────────────────────────

    def process_playlist(
        self,
        session: Session,
        meta: dict,
        downloaded_lookup: Optional[DownloadedLookup] = None,
    ) -> dict:
        jspf = self.fetch_jspf(meta["mbid"])
        title = jspf.get("title") or meta["title"]
        tracks = jspf.get("track", []) or []

        resolved_members = []   # (track, entry) already on disk
        queued_missing = 0
        unresolved_failures = 0
        if downloaded_lookup is None:
            downloaded_lookup = self._downloaded_lookup(session)

        from src.discovery.listenbrainz import ListenBrainzDiscovery
        ingester = ListenBrainzDiscovery()

        for entry in tracks:
            mbid, etitle, eartist, edur = self._parse_track(entry)

            local = self._resolve_local(session, mbid, etitle, eartist, edur, downloaded_lookup)

            if local is not None:
                resolved_members.append((local, entry))
                continue

            # Not in library at all → create synthetic pending Track via the
            # existing CF ingestion machinery (uri `mb:{mbid}`, V9-idempotent).
            rec = {
                "recording_mbid": mbid,
                "recording_name": etitle,
                "artist_name": eartist,
            }
            try:
                created = ingester._ingest_recommendation(rec, session, kind=meta["kind"])
            except Exception as exc:
                logger.warning("Weekly ingest failed for MBID %s: %s", mbid, exc)
                created = False

            if created:
                queued_missing += 1
            elif not etitle or not eartist:
                unresolved_failures += 1
            else:
                # Track row existed but wasn't a download-ready hit (e.g.
                # still pending from an earlier run) — count as member-pending.
                pending = self._find_any_track(session, mbid, etitle, eartist, edur)
                if pending is not None:
                    resolved_members.append((pending, entry))
                else:
                    unresolved_failures += 1

        # Export portable m3u of everything already on disk (V8).
        m3u_path = None
        members_on_disk = [
            (t.file_path, t.artist, t.title, t.duration_ms)
            for t, _e in resolved_members
            if t.file_path and t.status == TrackStatus.DOWNLOADED.value
        ]
        if members_on_disk:
            from src.discovery.m3u_export import export_playlist
            out = export_playlist(title, members_on_disk)
            m3u_path = str(out) if out else None

        summary = {
            "name": title,
            "entries": len(tracks),
            "resolved_local": len(resolved_members),
            "queued_missing": queued_missing,
            "unresolved": unresolved_failures,
            "m3u_path": m3u_path,
        }
        logger.info("[DISCOVER_WEEKLY] %s", summary)
        return summary

    # ── Resolution ────────────────────────────────────────────────────────────

    def _resolve_local(
        self,
        session: Session,
        mbid: str,
        title: str,
        artist: str,
        duration_ms: Optional[int],
        downloaded_lookup: Optional[DownloadedLookup] = None,
    ) -> Optional[Track]:
        """Download-ready local hit? MBID exact first, then fuzzy ±5s (V7: skip blocked)."""
        if mbid:
            t = (
                session.query(Track)
                .filter(
                    Track.mb_recording_id == mbid,
                    Track.status == TrackStatus.DOWNLOADED.value,
                    Track.file_path.isnot(None),
                    Track.blocked.is_(False),
                )
                .first()
            )
            if t is not None:
                return t

        return self._fuzzy_match(session, title, artist, duration_ms, downloaded_lookup)

    @staticmethod
    def _downloaded_lookup(session: Session) -> DownloadedLookup:
        """Index normalized local metadata once for weekly-playlist matching.

        Loads only the columns matching and m3u export read, so the index of a
        50k+ track library stays small.
        """
        from sqlalchemy.orm import load_only

        lookup: DownloadedLookup = {}
        tracks = session.query(Track).options(load_only(
            Track.id, Track.title, Track.artist, Track.duration_ms,
            Track.file_path, Track.status, Track.blocked,
        )).filter(
            Track.status == TrackStatus.DOWNLOADED.value,
            Track.file_path.isnot(None),
            Track.blocked.is_(False),
        ).yield_per(500)
        for track in tracks:
            lookup.setdefault((_norm(track.title), _norm(track.artist)), []).append(track)
        return lookup

    def _fuzzy_match(
        self,
        session: Session,
        title: str,
        artist: str,
        duration_ms: Optional[int],
        downloaded_lookup: Optional[DownloadedLookup] = None,
    ) -> Optional[Track]:
        if not title or not artist:
            return None

        n_title = _norm(title)
        n_artist = _norm(artist)
        if not n_title or not n_artist:
            return None
        if downloaded_lookup is None:
            downloaded_lookup = self._downloaded_lookup(session)

        for t in downloaded_lookup.get((n_title, n_artist), []):
            if duration_ms and t.duration_ms:
                if abs(t.duration_ms - duration_ms) > DURATION_TOLERANCE_MS:
                    continue
            logger.info(
                "[DISCOVER_WEEKLY] fuzzy-resolved '%s' by '%s' → track %d",
                title, artist, t.id,
            )
            return t
        return None

    def _find_any_track(
        self, session: Session, mbid: str, title: str, artist: str, duration_ms: Optional[int]
    ) -> Optional[Track]:
        if mbid:
            t = session.query(Track).filter(Track.mb_recording_id == mbid).first()
            if t is not None and not t.blocked:
                return t
        return self._fuzzy_pending(session, title, artist, duration_ms)

    def _fuzzy_pending(
        self, session: Session, title: str, artist: str, duration_ms: Optional[int]
    ) -> Optional[Track]:
        """Any-status fuzzy match (used to avoid duplicate synthetic rows)."""
        if not title or not artist:
            return None
        n_title, n_artist = _norm(title), _norm(artist)
        if not n_title or not n_artist:
            return None
        title_token = max(n_title.split(), key=len)
        artist_token = max(n_artist.split(), key=len)
        candidates = session.query(Track).filter(
            Track.blocked.is_(False),
            Track.title.ilike(f"%{title_token}%"),
            Track.artist.ilike(f"%{artist_token}%"),
        ).yield_per(500)
        for t in candidates:
            if t.blocked:
                continue
            if _norm(t.title) == n_title and _norm(t.artist) == n_artist:
                return t
        return None

    # ── Parsing helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _parse_track(entry: dict) -> tuple[str, str, str, Optional[int]]:
        """JSPF track → (recording_mbid, title, artist, duration_ms|None)."""
        identifier = entry.get("identifier")
        if isinstance(identifier, list):
            identifier = identifier[0] if identifier else ""
        m = _MBID_URI_RE.search(identifier or "")
        mbid = m.group(1) if m else ""

        title = entry.get("title") or ""
        creator = entry.get("creator") or ""

        ext = entry.get("extension") or {}
        lb_ext: dict[str, Any] = next(
            (v for k, v in ext.items() if "listenbrainz" in k.lower()), {}
        )
        artists = lb_ext.get("artists") or []
        if not creator and artists:
            name = (artists[0].get("artist") or {}).get("name")
            creator = name or ""

        duration = entry.get("duration")
        duration_ms = int(duration) if duration else None

        return mbid, title, creator, duration_ms

    @staticmethod
    def _match_weekly(title: str) -> Optional[str]:
        low = (title or "").lower()
        for needle, kind in WEEKLY_KINDS.items():
            if needle in low:
                return kind
        return None

    @staticmethod
    def _mbid_from_identifier(identifier: str) -> str:
        m = re.search(r"/playlist/([0-9a-f-]{36})", identifier or "", re.I)
        return m.group(1) if m else ""

    # ── HTTP ──────────────────────────────────────────────────────────────────

    def _get(self, url: str) -> dict:
        last_exc: Optional[BaseException] = None
        failures = 0
        challenge_retries = 0
        while failures < 3:
            if not self._rl.is_healthy("listenbrainz"):
                break
            try:
                resp = self._provider_limiter.observe_call(
                    "listenbrainz", self._http.get, url, timeout=30,
                )
            except LB_REQUEST_EXCEPTIONS as exc:
                last_exc = exc
                self._rl.record_failure("listenbrainz")
                failures += 1
                continue

            if resp.status_code == 200:
                if is_browser_challenge(resp):
                    if challenge_retries >= len(CHALLENGE_BACKOFF_S):
                        raise RuntimeError("ListenBrainz browser challenge persisted after retries")
                    delay = CHALLENGE_BACKOFF_S[challenge_retries]
                    challenge_retries += 1
                    logger.warning("ListenBrainz browser challenge; retry %d in %.0fs", challenge_retries, delay)
                    import time as _time
                    _time.sleep(delay)
                    continue
                self._rl.record_success("listenbrainz")
                return resp.json()

            self._rl.record_failure("listenbrainz")
            if resp.status_code == 429:
                import time as _time
                retry_after = float(resp.headers.get("Retry-After", 5))
                _time.sleep(min(retry_after, 10))
                failures += 1
                continue

            raise RuntimeError(f"ListenBrainz HTTP {resp.status_code} for {url}")

        raise RuntimeError(f"ListenBrainz unreachable after retries: {last_exc}")
