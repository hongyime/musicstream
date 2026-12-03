"""ingestion/lyrics.py — zero-cost synced lyrics from LRCLIB (plan item D).

Opt-in (ENABLE_LYRICS=true). Runs after the quality cutoff, on the final file:

  * syncedLyrics → UTF-8 ``<stem>.lrc`` sidecar (Navidrome/Jellyfin read it)
    plus the plain text embedded (ID3 USLT / Vorbis LYRICS / MP4 ©lyr)
  * plainLyrics only → embedded text, no sidecar
  * 404, timeouts, bad JSON, tag-write errors → logged, never fatal

Embedding rewrites the audio file, so the track's sha256/size are refreshed
to keep the integrity checker from flagging the new bytes as corruption.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

import requests

from src.rate_limiter import AdaptiveProviderLimiter, ProviderThrottleError, get_adaptive_provider_limiter

logger = logging.getLogger(__name__)

LRCLIB_GET_URL = "https://lrclib.net/api/get"
LRCLIB_SEARCH_URL = "https://lrclib.net/api/search"
# /api/get needs an exact signature match; the search fallback accepts a row
# within this many seconds of the track (measured: 25% -> 50% hit rate).
_SEARCH_DURATION_TOLERANCE_S = 3.0
USER_AGENT = "musicstream/3 (+https://github.com/hongyime/musicstream)"
_TIMESTAMP = re.compile(r"^\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]\s?")


def lyrics_enabled() -> bool:
    return os.environ.get("ENABLE_LYRICS", "false").strip().lower() in {"1", "true", "yes", "on"}


class LyricsFetcher:
    def __init__(
        self,
        http: Optional[requests.Session] = None,
        enabled: Optional[bool] = None,
        limiter: Optional[AdaptiveProviderLimiter] = None,
    ) -> None:
        self._enabled = lyrics_enabled() if enabled is None else enabled
        self._http = http or requests.Session()
        if http is None:
            self._http.headers.update({"User-Agent": USER_AGENT})
        self._limiter = limiter

    def enrich(self, file_path: str, track: Any) -> str:
        """Fetch and attach lyrics. Returns synced|plain|miss|disabled|error."""
        if not self._enabled:
            return "disabled"
        try:
            payload = self._lookup(track)
        except ProviderThrottleError:
            logger.info("LRCLIB throttled; skipping lyrics for track %s", getattr(track, "id", "?"))
            return "error"
        except (requests.RequestException, ValueError) as exc:
            logger.info("LRCLIB lookup failed for track %s: %s", getattr(track, "id", "?"), exc)
            return "error"
        if payload is None:
            return "miss"

        synced = (payload.get("syncedLyrics") or "").strip()
        plain = (payload.get("plainLyrics") or "").strip() or self._strip_timestamps(synced)
        if not synced and not plain:
            return "miss"
        try:
            if plain:
                self._embed(file_path, plain)
                self._refresh_integrity(file_path, track)
            if synced:
                Path(file_path).with_suffix(".lrc").write_text(synced, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 — lyrics must never fail a download
            logger.warning("Writing lyrics failed for %s: %s", file_path, exc)
            return "error"
        return "synced" if synced else "plain"

    # ── internals ────────────────────────────────────────────────────────────

    def _lookup(self, track: Any) -> Optional[dict]:
        params: dict[str, Any] = {"track_name": track.title, "artist_name": track.artist}
        if getattr(track, "album", None):
            params["album_name"] = track.album
        if getattr(track, "duration_ms", None):
            params["duration"] = round(track.duration_ms / 1000)
        resp = self._get(LRCLIB_GET_URL, params)
        if resp.status_code == 404:
            return self._search(track)
        if resp.status_code != 200:
            raise requests.HTTPError(f"LRCLIB HTTP {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("LRCLIB returned a non-object body")
        return data

    def _get(self, url: str, params: dict[str, Any]) -> Any:
        limiter = self._limiter or get_adaptive_provider_limiter()
        return limiter.observe_call(
            "lrclib", self._http.get, url, params=params, timeout=10, enforce=True,
        )

    def _search(self, track: Any) -> Optional[dict]:
        resp = self._get(LRCLIB_SEARCH_URL, {"track_name": track.title, "artist_name": track.artist})
        if resp.status_code != 200:
            return None
        rows = resp.json()
        if not isinstance(rows, list):
            raise ValueError("LRCLIB search returned a non-list body")
        expected = (track.duration_ms or 0) / 1000.0
        close = [
            r for r in rows
            if isinstance(r, dict) and track.duration_ms
            and abs(float(r.get("duration") or 0) - expected) <= _SEARCH_DURATION_TOLERANCE_S
        ]
        close.sort(key=lambda r: (not r.get("syncedLyrics"), abs(float(r.get("duration") or 0) - expected)))
        return close[0] if close else None

    @staticmethod
    def _strip_timestamps(synced: str) -> str:
        return "\n".join(_TIMESTAMP.sub("", line) for line in synced.splitlines()).strip()

    @staticmethod
    def _embed(file_path: str, text: str) -> None:
        ext = Path(file_path).suffix.lower()
        if ext == ".mp3":
            from mutagen.id3 import ID3, USLT, ID3NoHeaderError
            try:
                tags = ID3(file_path)
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("USLT")
            tags.add(USLT(encoding=3, lang="eng", desc="", text=text))
            tags.save(file_path)
        elif ext == ".flac":
            from mutagen.flac import FLAC
            flac = FLAC(file_path)
            flac["LYRICS"] = text
            flac.save()
        elif ext in {".m4a", ".mp4"}:
            from mutagen.mp4 import MP4
            mp4 = MP4(file_path)
            mp4["\xa9lyr"] = [text]
            mp4.save()
        else:
            raise ValueError(f"unsupported format for embedded lyrics: {ext}")

    @staticmethod
    def _refresh_integrity(file_path: str, track: Any) -> None:
        from src.utils import compute_sha256

        track.file_sha256 = compute_sha256(file_path)
        track.file_size_bytes = os.path.getsize(file_path)
