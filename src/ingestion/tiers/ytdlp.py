from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import threading
import unicodedata
import uuid
from typing import TYPE_CHECKING, Any, Optional

import yt_dlp  # type: ignore[import-untyped]
from yt_dlp.networking.impersonate import ImpersonateTarget

from src.exceptions import DownloadError
from src.models import Track
from src.rate_limiter import (
    classify_provider_failure,
    extract_retry_after,
    is_youtube_bot_challenge,
)
from src.ingestion import tier_errors as te
from src.ingestion.downloader import YTMUSICAPI_AVAILABLE, YTMusic
logger = logging.getLogger("src.ingestion.downloader")
errors_logger = logging.getLogger("errors")

TEMP_DIR: str = os.environ.get("TEMP_DIR", "temp")


_DURATION_TOLERANCE_S = 5  # ±5 seconds for duration validation
# Candidate tiers validate duration only after downloading, so wrong-length candidates are expensive.


_MAX_CANDIDATE_DURATION_REJECTIONS = 2
# B1: pending IDs are paged with a keyset cursor, this many per query.


def _yt_dlp_extractor_args() -> dict[str, dict[str, list[str]]]:
    """Shared YouTube extractor configuration, including the optional PO-token service."""
    args: dict[str, dict[str, list[str]]] = {
        # bgutil-ytdlp-pot-provider 2.x only supports WEBPO_CLIENTS; keep
        # YouTube player requests on clients for which it can mint PO tokens.
        "youtube": {"player_client": ["web", "mweb"]},
    }
    provider_url = os.environ.get("YTDLP_POT_PROVIDER_URL", "").strip()
    if provider_url:
        args["youtubepot-bgutilhttp"] = {"base_url": [provider_url]}
    return args


class _YoutubeCookieWarningLogger:
    """Capture yt-dlp's signal that a YouTube cookie snapshot was rotated."""

    _INVALID_COOKIE_WARNING = "the provided youtube account cookies are no longer valid"

    def __init__(self) -> None:
        self.invalid_youtube_cookies = False

    def warning(self, message: object, *_args, **_kwargs) -> None:
        if self._INVALID_COOKIE_WARNING in str(message).casefold():
            self.invalid_youtube_cookies = True

    def debug(self, *_args, **_kwargs) -> None:
        pass

    def error(self, *_args, **_kwargs) -> None:
        pass


class YtdlpTiersMixin:

    if TYPE_CHECKING:
        _daemon_run_id: Optional[int]
        _tier1_enabled: bool
        _spotiflac_services: list[str]
        _provider_limiter: Any
        _tmp_cookie_files: set[str]
        _cookie_snapshot_lock: Any
        _cookie_snapshot_sources: dict[str, tuple[str, int, int, int, int]]
        _stale_cookie_sources: dict[str, tuple[str, int, int, int, int]]
        _tagger: Any
        _organiser: Any
        _fail_tls: Any
        _BAD_TITLE_TOKENS: Any
        _OFFICIAL_TITLE_TOKENS: Any

        def _note_fail(self, reason: Any) -> None: ...
        def _record_attempt(self, *args: Any, **kwargs: Any) -> None: ...
        def _provider_limiter_instance(self) -> Any: ...
        def _is_content_error(self, *args: Any) -> bool: ...
        def _is_youtube_session_rate_limited(self, *args: Any) -> bool: ...
    def _tier2_ytdlp_ytm(self, track: Track) -> Optional[str]:
        """
        Search via ytmusicapi (songs → videos → no filter), download with yt-dlp
        bestaudio → FFmpeg → MP3 320kbps. Validates duration ±5s.
        Returns temp file path or None.
        """
        if not YTMUSICAPI_AVAILABLE:
            self._note_fail(te.NOT_AVAILABLE)
            return None

        # ytmusicapi returns YouTube Music video IDs.  Without cookies those
        # are all Premium-gated and return "Requested format is not available".
        # Skip the tier entirely when cookies.txt is absent or empty to avoid
        # burning 30+ seconds on guaranteed failures.
        cookies_ok = os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 0
        if not cookies_ok:
            logger.info(
                "Tier 2 skipped for track %d: CDP-synced cookies.txt is empty — YouTube auth is unavailable.",
                track.id,
            )
            self._note_fail(te.NOT_AVAILABLE)
            return None

        query = f"{track.title} {track.artist}"

        # OFFICIAL_SOURCE_FILTER_V1: collect candidates with metadata across
        # filters, score via _score_youtube_candidate, sort by score desc.
        scored_candidates: list[tuple[int, str, Optional[int]]] = []
        raw_results_seen = 0
        seen_vids: set[str] = set()
        search_failure_reason: Optional[str] = None
        for search_filter in ("songs", "videos"):
            permit = self._provider_limiter_instance().acquire("youtube")
            if permit is None:
                self._note_fail(te.THROTTLE_SKIP)
                logger.info("Adaptive limiter skipped YouTube Music search for track %d", track.id)
                return None
            try:
                ytm = YTMusic()
                results = ytm.search(query=query, filter=search_filter, limit=4)
            except Exception as exc:
                bot_challenge = is_youtube_bot_challenge(exc)
                failure_reason = te.BOT_CHALLENGE if bot_challenge else classify_provider_failure(exc)
                self._provider_limiter_instance().complete(
                    permit,
                    success=False,
                    failure_reason=failure_reason,
                    retry_after_s=extract_retry_after(exc),
                )
                if bot_challenge:
                    self._note_fail(te.BOT_CHALLENGE)
                    logger.warning("YouTube Music bot challenge for track %d: %s", track.id, exc)
                    return None
                search_failure_reason = search_failure_reason or failure_reason
                logger.warning("ytmusicapi search (filter=%s) failed: %s", search_filter, exc)
                continue

            if results:
                self._provider_limiter_instance().complete(permit, success=True)
            else:
                self._provider_limiter_instance().complete(
                    permit, success=False, failure_reason=te.NO_CANDIDATES,
                )
            try:
                for result in results:
                    raw_results_seen += 1
                    vid = result.get("videoId")
                    if not vid or vid in seen_vids:
                        continue
                    seen_vids.add(vid)
                    # Build an info-shaped dict for the scorer
                    artists_field = result.get("artists") or []
                    primary_channel = artists_field[0].get("name") if artists_field else ""
                    duration_seconds = None
                    dur = result.get("duration_seconds") or result.get("duration")
                    if isinstance(dur, int):
                        duration_seconds = dur
                    elif isinstance(dur, str) and ":" in dur:
                        # mm:ss or h:mm:ss
                        parts = [int(p) for p in dur.split(":") if p.isdigit()]
                        if len(parts) == 2:
                            duration_seconds = parts[0] * 60 + parts[1]
                        elif len(parts) == 3:
                            duration_seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
                    info_shape = {
                        "title": result.get("title") or "",
                        "channel": primary_channel,
                        "uploader": primary_channel,
                        "duration": duration_seconds,
                    }
                    score = self._score_youtube_candidate(info_shape, track)
                    # Songs filter implicitly ARE official audio on YT Music;
                    # bonus +50 to prefer them over the videos filter
                    if search_filter == "songs":
                        score += 50
                    scored_candidates.append((score, vid, duration_seconds))
            except Exception as exc:
                logger.warning("Could not process ytmusicapi search results (filter=%s): %s", search_filter, exc)

        if not scored_candidates:
            self._log_tier2_nocand(
                track, searched=raw_results_seen, rejected_duration=0, best_score=None,
            )
            self._note_fail(search_failure_reason or te.NO_CANDIDATES)
            return None

        # Sort by score desc, drop negatives
        scored_candidates.sort(key=lambda kv: kv[0], reverse=True)
        # The "videos" filter returns no duration, so those candidates can only be
        # rejected after a full download. Skip them when the expected length is known.
        rejected_duration = 0
        if track.duration_ms is not None:
            unknown_duration = [c for c in scored_candidates if c[0] >= 0 and c[2] is None]
            if unknown_duration:
                rejected_duration = len(unknown_duration)
                logger.info(
                    "Tier 2: skipping %d candidate(s) with unknown duration for track %d",
                    len(unknown_duration), track.id,
                )
                scored_candidates = [c for c in scored_candidates if c[2] is not None]
        if scored_candidates and scored_candidates[0][0] < 0:
            self._log_tier2_nocand(
                track,
                searched=len(scored_candidates) + rejected_duration,
                rejected_duration=rejected_duration,
                best_score=scored_candidates[0][0],
            )
            logger.info(
                "Tier 2: no official-grade candidate for track %d (best score=%d) — skipping tier",
                track.id, scored_candidates[0][0],
            )
            self._note_fail(search_failure_reason or te.NO_CANDIDATES)
            return None
        candidates = [vid for score, vid, _ in scored_candidates if score >= 0]
        if not candidates:
            if not scored_candidates:
                self._log_tier2_nocand(
                    track, searched=rejected_duration,
                    rejected_duration=rejected_duration, best_score=None,
                )
            self._note_fail(search_failure_reason or te.CONTENT_MISS)
            return None
        logger.info(
            "Tier 2 [official-filter] track %d: %d candidates, top score=%d",
            track.id, len(candidates), scored_candidates[0][0],
        )

        duration_rejections = 0
        for video_id in candidates:
            permit = self._provider_limiter_instance().acquire("youtube")
            if permit is None:
                self._note_fail(te.THROTTLE_SKIP)
                logger.info("Adaptive limiter skipped YouTube Tier 2 for track %d", track.id)
                return None

            out_stem = os.path.join(TEMP_DIR, str(uuid.uuid4()))
            ydl_opts = self._build_mp3_opts(out_stem)
            duration_gate = self._attach_duration_filter(ydl_opts, track)
            cookie_snapshot = ydl_opts.get("cookiefile")
            url = f"https://www.youtube.com/watch?v={video_id}"

            try:
                info = self._run_ytdlp_with_cookie_fallback(
                    ydl_opts, lambda ydl: ydl.extract_info(url, download=True),
                )

                if duration_gate["rejected_s"] is not None:
                    errors_logger.warning(
                        "[DURATION_MISMATCH] %s | %s | expected=%.0fms | got=%.0fs | tier=2 vid=%s (pre-download)",
                        track.title, track.artist, track.duration_ms,
                        duration_gate["rejected_s"], video_id,
                    )
                    duration_rejections += 1
                    if self._reject_for_duration(permit, track, 2, duration_rejections):
                        break
                    continue

                downloaded = self._find_output_file(out_stem)
                if not downloaded or not os.path.exists(downloaded):
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.CONTENT_MISS,
                    )
                    continue

                # Duration validation ±5s
                if track.duration_ms is not None and info is not None:
                    expected_s = track.duration_ms / 1000.0
                    got_s = info.get("duration") or 0
                    delta = abs(got_s - expected_s)
                    if delta > _DURATION_TOLERANCE_S:
                        errors_logger.warning(
                            "[DURATION_MISMATCH] %s | %s | expected=%.0fms | got=%.0fs | delta=%.1fs | tier=2 vid=%s",
                            track.title, track.artist,
                            track.duration_ms, got_s, delta, video_id,
                        )
                        os.remove(downloaded)
                        duration_rejections += 1
                        if self._reject_for_duration(permit, track, 2, duration_rejections):
                            break
                        continue

                self._provider_limiter_instance().complete(permit, success=True)
                return downloaded

            except Exception as exc:
                bot_challenge = is_youtube_bot_challenge(exc)
                if self._is_youtube_session_rate_limited(exc):
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.RATE_LIMITED,
                        retry_after_s=extract_retry_after(exc),
                    )
                    logger.warning(
                        "YouTube session rate-limited for track %d; circuit breaker opened",
                        track.id,
                    )
                    return None
                if bot_challenge:
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.BOT_CHALLENGE,
                        retry_after_s=extract_retry_after(exc),
                    )
                    self._note_fail(te.BOT_CHALLENGE)
                    logger.warning("YouTube bot challenge for track %d: %s", track.id, exc)
                    return None
                if self._is_content_error(exc):
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.CONTENT_MISS,
                    )
                    logger.info(
                        "Tier 2 video %s content-restricted for track %d — trying next candidate: %s",
                        video_id, track.id, exc,
                    )
                else:
                    self._provider_limiter_instance().complete(
                        permit, success=False,
                        failure_reason=classify_provider_failure(exc),
                        retry_after_s=extract_retry_after(exc),
                    )
                    raise DownloadError(f"Tier 2 yt-dlp download failed: {exc}") from exc
            finally:
                self._release_cookie_snapshot(cookie_snapshot)

        self._note_fail(search_failure_reason or te.CONTENT_MISS)
        return None

    # ── Tier 4: yt-dlp YouTube direct search ─────────────────────────────────

    # OFFICIAL_SOURCE_FILTER_V1: scoring rules to prefer official audio over
    # lyric videos / fan uploads / 8D / sped-up / reaction content.


    def _log_tier2_nocand(
        self, track: Track, searched: int, rejected_duration: int,
        best_score: Optional[int],
    ) -> None:
        logger.info(
            "tier2_nocand class=%s track=%d searched=%d rejected_dur=%d rejected_score=%d",
            te.classify_no_candidates(searched, rejected_duration, best_score),
            track.id, searched, rejected_duration,
            best_score if best_score is not None else -999,
        )

    def _score_youtube_candidate(self, info: dict, track: Track) -> int:
        """OFFICIAL_SOURCE_FILTER_V1: score a yt-dlp/ytmusic candidate.

        Higher = more likely to be the official master recording. Returns a
        signed int. Caller picks the highest-scoring candidate that passes
        duration check.

        Inputs (info):
            channel / uploader / channel_url — channel identity
            title — video title
            duration — seconds
            view_count — popularity tiebreaker

        Heuristics:
            +200 channel ends in ' - Topic' (auto-gen master-recording channel)
            +150 channel contains 'VEVO' or exact artist name
            +60  title contains 'official audio' or 'official music video'
            -150 title token in _BAD_TITLE_TOKENS
                  (unless that token also appears in track.title — e.g.
                   a song literally called 'Live')
            duration delta penalty: -2 per second of |actual - expected|
        """
        score = 0

        title = (info.get("title") or "").lower()
        channel = (info.get("channel") or info.get("uploader") or "").lower()
        track_title_l = (track.title or "").lower()
        track_artist_l = (track.artist or "").lower()

        # Channel: Topic and VEVO are the gold standard
        if channel.endswith(" - topic"):
            score += 200
        if "vevo" in channel:
            score += 150
        # Exact artist channel name match (cleaned)
        if track_artist_l and track_artist_l in channel:
            score += 80

        # Title: official markers
        for tok in self._OFFICIAL_TITLE_TOKENS:
            if tok in title:
                score += 60
                break

        # Title: bad tokens — only penalise if NOT in original track title
        for bad in self._BAD_TITLE_TOKENS:
            if bad in title and bad not in track_title_l:
                score -= 150

        # Duration penalty
        if track.duration_ms is not None:
            expected_s = track.duration_ms / 1000.0
            got_s = info.get("duration") or 0
            if got_s:
                delta = abs(got_s - expected_s)
                score -= int(delta * 2)
                if delta > _DURATION_TOLERANCE_S:
                    score -= 200  # hard penalty over tolerance

        return score


    def _tier4_ytdlp_youtube(self, track: Track) -> Optional[str]:
        """
        Search YouTube with ytsearch12 using two query variants:
          - "{title} {artist} audio"
          - "{title} {artist} official audio"
        Returns temp file path (MP3 320kbps) or None.

        OFFICIAL_SOURCE_FILTER_V1: instead of downloading the first hit,
        flat-extract all results, score each via _score_youtube_candidate,
        download the highest-scoring candidate (must score >= 0).
        """
        queries = [
            f"ytsearch12:{track.title} {track.artist} audio",
            f"ytsearch12:{track.title} {track.artist} official audio",
        ]

        # OFFICIAL_SOURCE_FILTER_V1: collect candidates across queries, score, sort.
        candidates: list[dict] = []
        seen_ids: set[str] = set()
        flat_failure_reason: Optional[str] = None
        for query in queries:
            permit = self._provider_limiter_instance().acquire("youtube")
            if permit is None:
                self._note_fail(te.THROTTLE_SKIP)
                logger.info("Adaptive limiter skipped YouTube Tier 4 search for track %d", track.id)
                return None
            flat_opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "extract_flat": "in_playlist",
                "noplaylist": False,
                "ignoreerrors": True,
                "extractor_args": _yt_dlp_extractor_args(),
            }
            cookie_snapshot = self._attach_cookie_snapshot(flat_opts)
            try:
                flat = self._run_ytdlp_with_cookie_fallback(
                    flat_opts, lambda ydl: ydl.extract_info(query, download=False),
                )
            except Exception as exc:
                bot_challenge = is_youtube_bot_challenge(exc)
                if self._is_youtube_session_rate_limited(exc):
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.RATE_LIMITED,
                        retry_after_s=extract_retry_after(exc),
                    )
                    self._note_fail(te.RATE_LIMITED)
                    logger.warning("YouTube session rate-limited (flat); CB opened")
                    return None
                if bot_challenge:
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.BOT_CHALLENGE,
                        retry_after_s=extract_retry_after(exc),
                    )
                    self._note_fail(te.BOT_CHALLENGE)
                    logger.warning("YouTube bot challenge during Tier 4 search for track %d: %s", track.id, exc)
                    return None
                self._provider_limiter_instance().complete(
                    permit, success=False, failure_reason=classify_provider_failure(exc),
                    retry_after_s=extract_retry_after(exc),
                )
                flat_failure_reason = flat_failure_reason or classify_provider_failure(exc)
                logger.warning("Tier 4 flat-extract '%s' failed: %s", query, exc)
                continue
            finally:
                self._release_cookie_snapshot(cookie_snapshot)
            if (flat or {}).get("entries"):
                self._provider_limiter_instance().complete(permit, success=True)
            else:
                self._provider_limiter_instance().complete(
                    permit, success=False, failure_reason=te.NO_CANDIDATES,
                )
            for entry in (flat or {}).get("entries") or []:
                if not entry:
                    continue
                vid = entry.get("id") or entry.get("url")
                if not vid or vid in seen_ids:
                    continue
                seen_ids.add(vid)
                candidates.append(entry)

        if not candidates:
            logger.info("Tier 4: no candidates from flat-extract for track %d", track.id)
            self._note_fail(flat_failure_reason or te.NO_CANDIDATES)
            return None

        # Score and sort
        scored = [(self._score_youtube_candidate(c, track), c) for c in candidates]
        scored.sort(key=lambda kv: kv[0], reverse=True)
        # Log top-3 for debug visibility
        if scored:
            top3 = scored[:3]
            logger.info(
                "Tier 4 [official-filter] track %d ('%s' / '%s'): top candidates = %s",
                track.id, track.title, track.artist,
                [(s, (c.get("title") or "")[:50], (c.get("channel") or c.get("uploader") or "")[:30]) for s, c in top3],
            )

        # Try in score order; reject anything with score < 0 (hard fail)
        duration_rejections = 0
        for score, cand in scored:
            if score < 0:
                logger.info(
                    "Tier 4: no official-grade candidate for track %d (best score=%d) — giving up tier",
                    track.id, scored[0][0] if scored else -999,
                )
                self._note_fail(flat_failure_reason or te.NO_CANDIDATES)
                return None

            video_id = cand.get("id") or cand.get("url")
            if not video_id:
                continue
            url = f"https://www.youtube.com/watch?v={video_id}"

            permit = self._provider_limiter_instance().acquire("youtube")
            if permit is None:
                self._note_fail(te.THROTTLE_SKIP)
                logger.info("Adaptive limiter skipped YouTube Tier 4 download for track %d", track.id)
                return None

            out_stem = os.path.join(TEMP_DIR, str(uuid.uuid4()))
            ydl_opts = self._build_mp3_opts(out_stem)
            duration_gate = self._attach_duration_filter(ydl_opts, track)
            cookie_snapshot = ydl_opts.get("cookiefile")
            try:
                result = self._run_ytdlp_with_cookie_fallback(
                    ydl_opts, lambda ydl: ydl.extract_info(url, download=True),
                )
            except Exception as exc:
                reason = te.CONTENT_MISS if self._is_content_error(exc) else classify_provider_failure(exc)
                bot_challenge = is_youtube_bot_challenge(exc)
                if self._is_youtube_session_rate_limited(exc):
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.RATE_LIMITED,
                        retry_after_s=extract_retry_after(exc),
                    )
                    self._note_fail(te.RATE_LIMITED)
                    logger.warning("YouTube session rate-limited; CB opened, stopping Tier 4")
                    return None
                if bot_challenge:
                    self._provider_limiter_instance().complete(
                        permit, success=False, failure_reason=te.BOT_CHALLENGE,
                        retry_after_s=extract_retry_after(exc),
                    )
                    self._note_fail(te.BOT_CHALLENGE)
                    logger.warning("YouTube bot challenge for track %d: %s", track.id, exc)
                    return None
                self._provider_limiter_instance().complete(
                    permit, success=False, failure_reason=reason,
                    retry_after_s=extract_retry_after(exc),
                )
                logger.warning("Tier 4 download '%s' failed: %s", url, exc)
                continue
            finally:
                self._release_cookie_snapshot(cookie_snapshot)

            if duration_gate["rejected_s"] is not None:
                errors_logger.warning(
                    "[DURATION_MISMATCH] %s | %s | expected=%.0fms | got=%.0fs | tier=4 vid=%s (pre-download)",
                    track.title, track.artist, track.duration_ms,
                    duration_gate["rejected_s"], video_id,
                )
                duration_rejections += 1
                if self._reject_for_duration(permit, track, 4, duration_rejections):
                    break
                continue

            downloaded = self._find_output_file(out_stem)
            if not downloaded or not os.path.exists(downloaded) or os.path.getsize(downloaded) == 0:
                self._provider_limiter_instance().complete(
                    permit, success=False, failure_reason=te.CONTENT_MISS,
                )
                continue

            got_s = (result or {}).get("duration")
            if track.duration_ms is not None and (
                got_s is None or abs(float(got_s) - track.duration_ms / 1000.0) > _DURATION_TOLERANCE_S
            ):
                errors_logger.warning(
                    "[DURATION_MISMATCH] %s | %s | expected=%.0fms | got=%s | tier=4 vid=%s",
                    track.title, track.artist, track.duration_ms,
                    f"{float(got_s):.0f}s" if got_s is not None else "unknown",
                    video_id,
                )
                os.remove(downloaded)
                duration_rejections += 1
                if self._reject_for_duration(permit, track, 4, duration_rejections):
                    break
                continue

            self._provider_limiter_instance().complete(permit, success=True)
            logger.info(
                "Tier 4: track %d delivered via official-filtered candidate (score=%d, vid=%s)",
                track.id, score, video_id,
            )
            return downloaded

        self._note_fail(flat_failure_reason or te.CONTENT_MISS)
        return None

    # ── Tier 5: yt-dlp SoundCloud ─────────────────────────────────────────────


    def _tier5_ytdlp_soundcloud(self, track: Track) -> Optional[str]:
        """
        Search SoundCloud and validate title, artist, and duration before use.
        Returns temp file path (MP3 320kbps) or None.
        Always returns None on failure — scsearch is a known flaky extractor
        and should never raise into the tier chain or penalise the YouTube CB.
        """
        query = f"scsearch8:{track.title} {track.artist}"
        permit = self._provider_limiter_instance().acquire("soundcloud", enforce=False)
        assert permit is not None
        search_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "noplaylist": False,
            "ignoreerrors": True,
        }
        cookie_snapshot = self._attach_cookie_snapshot(search_opts)
        try:
            flat = self._run_ytdlp_with_cookie_fallback(
                search_opts, lambda ydl: ydl.extract_info(query, download=False),
            )
        except Exception as exc:
            reason = te.CONTENT_MISS if self._is_content_error(exc) else classify_provider_failure(exc)
            self._provider_limiter_instance().complete(
                permit, success=False, failure_reason=reason,
                retry_after_s=extract_retry_after(exc),
            )
            permit = None
            self._note_fail(reason)
            logger.warning("Tier 5 SoundCloud failed for track %d ('%s'): %s", track.id, track.title, exc)
            return None
        finally:
            self._release_cookie_snapshot(cookie_snapshot)

        candidates = []
        for entry in (flat or {}).get("entries") or []:
            if not entry:
                continue
            score = self._score_soundcloud_candidate(entry, track)
            if score is not None:
                candidates.append((score, entry))
        candidates.sort(key=lambda item: item[0], reverse=True)
        if not candidates:
            self._provider_limiter_instance().complete(
                permit, success=False, failure_reason=te.NO_CANDIDATES,
            )
            self._note_fail(te.NO_CANDIDATES)
            return None

        last_reason = te.CONTENT_MISS
        for _score, candidate in candidates:
            url = candidate.get("webpage_url") or candidate.get("original_url") or candidate.get("url")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                continue
            out_stem = os.path.join(TEMP_DIR, str(uuid.uuid4()))
            ydl_opts = self._build_mp3_opts(out_stem)
            download_cookie_snapshot = ydl_opts.get("cookiefile")
            try:
                result = self._run_ytdlp_with_cookie_fallback(
                    ydl_opts, lambda ydl: ydl.extract_info(url, download=True),
                )
                duration = (result or {}).get("duration")
                if track.duration_ms is not None:
                    if duration is None or abs(float(duration) - track.duration_ms / 1000.0) > _DURATION_TOLERANCE_S:
                        logger.info(
                            "Tier 5 SoundCloud duration mismatch or unavailable for track %d (got %s, expected %.1fs)",
                            track.id, f"{float(duration):.1f}s" if duration is not None else "unknown",
                            track.duration_ms / 1000.0,
                        )
                        last_reason = te.CONTENT_MISS
                        continue
                downloaded = self._find_output_file(out_stem)
                if downloaded and os.path.exists(downloaded) and os.path.getsize(downloaded) > 0:
                    self._provider_limiter_instance().complete(permit, success=True)
                    return downloaded
            except Exception as exc:
                last_reason = te.CONTENT_MISS if self._is_content_error(exc) else classify_provider_failure(exc)
                logger.warning("Tier 5 SoundCloud candidate failed for track %d: %s", track.id, exc)
            finally:
                self._release_cookie_snapshot(download_cookie_snapshot)

        self._provider_limiter_instance().complete(permit, success=False, failure_reason=last_reason)
        self._note_fail(last_reason)
        return None


    @staticmethod
    def _normalised_match_tokens(value: Optional[str]) -> set[str]:
        decomposed = unicodedata.normalize("NFKD", value or "")
        ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
        return {token for token in re.findall(r"[a-z0-9]+", ascii_text.lower()) if len(token) > 1}


    def _score_soundcloud_candidate(self, candidate: dict, track: Track) -> Optional[tuple[int, int]]:
        """Return a title/artist score for a candidate inside the duration limit."""
        expected_title = self._normalised_match_tokens(track.title)
        expected_artist = self._normalised_match_tokens(track.artist)
        actual_title = self._normalised_match_tokens(candidate.get("title"))
        actual_artist = self._normalised_match_tokens(
            " ".join(str(candidate.get(key) or "") for key in ("uploader", "artist", "channel"))
        )
        if not expected_title or not actual_title:
            return None
        title_coverage = len(expected_title & actual_title) / len(expected_title)
        artist_coverage = (
            len(expected_artist & (actual_artist | actual_title)) / len(expected_artist)
            if expected_artist else 1.0
        )
        if title_coverage < 0.6 or artist_coverage < 0.5:
            return None

        duration = candidate.get("duration")
        if duration is not None and track.duration_ms is not None:
            try:
                delta = abs(float(duration) - track.duration_ms / 1000.0)
            except (TypeError, ValueError):
                return None
            if delta > _DURATION_TOLERANCE_S:
                return None
        else:
            delta = _DURATION_TOLERANCE_S
        return (round(title_coverage * 100 + artist_coverage * 50 - delta), -round(delta))

    # ── Attempt recording ──────────────────────────────────────────────────────


    def _reject_for_duration(self, permit, track: Track, tier: int, rejections: int) -> bool:
        """Release a duration-rejected candidate's permit; True once the tier should stop."""
        self._provider_limiter_instance().complete(
            permit, success=False, failure_reason=te.CONTENT_MISS,
        )
        if rejections >= _MAX_CANDIDATE_DURATION_REJECTIONS:
            logger.info(
                "Tier %d: %d duration mismatches for track %d; abandoning tier",
                tier, rejections, track.id,
            )
            return True
        return False


    @staticmethod
    def _attach_duration_filter(opts: dict, track: Track) -> dict[str, Optional[float]]:
        """B1: reject wrong-length videos before yt-dlp downloads them.

        Installs a ``match_filter`` that vetoes a candidate whose metadata
        duration is outside ``_DURATION_TOLERANCE_S`` of the track's length.
        Returns a state dict; ``state["rejected_s"]`` holds the vetoed duration
        after the call. Candidates with no duration pass through so the
        post-download check still applies to them.
        """
        state: dict[str, Optional[float]] = {"rejected_s": None}
        if track.duration_ms is None:
            return state
        expected_s = track.duration_ms / 1000.0

        def _filter(info: dict, *, incomplete: bool = False) -> Optional[str]:
            got = info.get("duration")
            if got is None:
                return None
            if abs(float(got) - expected_s) > _DURATION_TOLERANCE_S:
                state["rejected_s"] = float(got)
                return f"duration {float(got):.0f}s outside {expected_s:.0f}s ±{_DURATION_TOLERANCE_S:.0f}s"
            return None

        opts["match_filter"] = _filter
        return state


    def _build_mp3_opts(self, out_stem: str) -> dict:
        """
        Build yt-dlp options for bestaudio → FFmpeg → MP3 320kbps output.
        Output template uses the stem; the final file will be {stem}.mp3.
        """
        opts: dict = {
            # Flexible format selector accepts any available audio stream.
            # Relies on FFmpeg post-processing to normalize output to MP3 320kbps.
            # This eliminates format availability as a failure point.
            "format": "bestaudio/best",
            "outtmpl": out_stem + ".%(ext)s",
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }
            ],
            "quiet": True,
            "no_warnings": True,
            "retries": 3,
            "fragment_retries": 3,
            "socket_timeout": 30,
            "skip_unavailable_fragments": True,
            "noplaylist": True,
            # Add per-request sleep at the yt-dlp level (on top of our throttle).
            # This slows down info extraction HTTP calls and reduces 429 likelihood.
            "sleep_interval_requests": 1,
            # Use curl_cffi's Chrome TLS fingerprint for YouTube requests.
            # The Python API requires an ImpersonateTarget; the CLI parses the
            # equivalent string before passing it to YoutubeDL.
            "impersonate": ImpersonateTarget.from_str("chrome"),
            "remote_components": ["ejs:github"],
            "extractor_args": _yt_dlp_extractor_args(),
        }

        self._attach_cookie_snapshot(opts)
        return opts


    def _run_ytdlp_with_cookie_fallback(self, opts: dict, operation):
        """Run yt-dlp and retry anonymously if YouTube rejects its cookie snapshot."""
        cookie_snapshot = opts.get("cookiefile")
        warning_logger = _YoutubeCookieWarningLogger() if cookie_snapshot else None
        invocation_opts = dict(opts)
        if warning_logger:
            # yt-dlp forwards report_warning to logger even with no_warnings
            # enabled; the adapter captures this one warning and drops others.
            invocation_opts["logger"] = warning_logger

        def invoke(options: dict):
            with yt_dlp.YoutubeDL(options) as ydl:
                return operation(ydl)

        first_error = None
        try:
            result = invoke(invocation_opts)
        except Exception as exc:
            if not warning_logger or not warning_logger.invalid_youtube_cookies:
                raise
            first_error = exc

        if warning_logger and warning_logger.invalid_youtube_cookies:
            self._mark_cookie_snapshot_invalid(cookie_snapshot)
            if first_error is not None or result is None:
                logger.warning(
                    "yt-dlp reports the YouTube account cookies are no longer valid; "
                    "retrying this request without cookies. The source cookies.txt was left unchanged."
                )
                anonymous_opts = dict(opts)
                anonymous_opts.pop("cookiefile", None)
                return invoke(anonymous_opts)
            logger.warning(
                "yt-dlp reports the YouTube account cookies are no longer valid; "
                "omitting the unchanged source cookies.txt on later requests."
            )

        return result


    @staticmethod
    def _cookie_source_signature(path: str, stat_result: os.stat_result) -> tuple[str, int, int, int, int]:
        return (
            os.path.abspath(path),
            stat_result.st_mtime_ns,
            stat_result.st_ctime_ns,
            stat_result.st_size,
            stat_result.st_ino,
        )


    def _mark_cookie_snapshot_invalid(self, snapshot_path: Optional[str]) -> None:
        if not snapshot_path:
            return
        lock = getattr(self, "_cookie_snapshot_lock", None)
        if lock is None:
            lock = self._cookie_snapshot_lock = threading.Lock()
        snapshot_sources = getattr(self, "_cookie_snapshot_sources", None)
        if snapshot_sources is None:
            snapshot_sources = self._cookie_snapshot_sources = {}
        stale_sources = getattr(self, "_stale_cookie_sources", None)
        if stale_sources is None:
            stale_sources = self._stale_cookie_sources = {}
        with lock:
            signature = snapshot_sources.get(snapshot_path)
            if signature:
                stale_sources[signature[0]] = signature


    def _find_output_file(self, out_stem: str) -> Optional[str]:
        """Find the downloaded file matching the stem (any audio extension)."""
        for ext in ("mp3", "m4a", "opus", "webm", "flac", "ogg"):
            candidate = out_stem + f".{ext}"
            if os.path.exists(candidate):
                return candidate
        return None


    def _attach_cookie_snapshot(self, opts: dict, cookies_src: str = "cookies.txt") -> Optional[str]:
        """Attach a unique writable cookie snapshot to one yt-dlp options dict.

        Read the source metadata before and after copying. If an operator
        replaces or edits cookies.txt during the copy, retry against the new
        mtime/size instead of handing yt-dlp a potentially torn jar. A fresh
        copy per call also prevents concurrent yt-dlp writers from sharing a
        cookie jar. If yt-dlp reports rotated YouTube auth cookies, failed
        requests retry anonymously and the unchanged source jar is skipped on
        later calls. Missing or unreadable cookies degrade to anonymous access.
        """
        lock = getattr(self, "_cookie_snapshot_lock", None)
        if lock is None:  # Keep __new__-constructed test instances supported.
            lock = self._cookie_snapshot_lock = threading.Lock()
        files = getattr(self, "_tmp_cookie_files", None)
        if files is None:
            files = self._tmp_cookie_files = set()
        snapshot_sources = getattr(self, "_cookie_snapshot_sources", None)
        if snapshot_sources is None:
            snapshot_sources = self._cookie_snapshot_sources = {}
        stale_sources = getattr(self, "_stale_cookie_sources", None)
        if stale_sources is None:
            stale_sources = self._stale_cookie_sources = {}

        with lock:
            for _ in range(2):
                tmp_path: Optional[str] = None
                try:
                    before = os.stat(cookies_src)
                    if before.st_size <= 0:
                        return None
                    source_signature = self._cookie_source_signature(cookies_src, before)
                    stale_signature = stale_sources.get(source_signature[0])
                    if stale_signature == source_signature:
                        logger.info(
                            "Omitting cookies.txt for yt-dlp because YouTube reported that its account cookies are invalid"
                        )
                        return None
                    if stale_signature is not None:
                        stale_sources.pop(source_signature[0], None)
                    os.makedirs(TEMP_DIR, exist_ok=True)
                    tmp = tempfile.NamedTemporaryFile(suffix=".txt", delete=False, dir=TEMP_DIR)
                    tmp_path = tmp.name
                    tmp.close()
                    shutil.copyfile(cookies_src, tmp_path)
                    after = os.stat(cookies_src)
                    before_signature = source_signature
                    after_signature = self._cookie_source_signature(cookies_src, after)
                    if before_signature != after_signature:
                        os.unlink(tmp_path)
                        continue
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                    files.add(tmp_path)
                    snapshot_sources[tmp_path] = source_signature
                    opts["cookiefile"] = tmp_path
                    return tmp_path
                except OSError as exc:
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                    logger.debug("Could not snapshot cookies.txt: %s", exc)
                    return None
        logger.debug("cookies.txt changed repeatedly while snapshotting; continuing without cookies")
        return None


    def _release_cookie_snapshot(self, path: Optional[str]) -> None:
        if not path:
            return
        files: set[str] = getattr(self, "_tmp_cookie_files", set())
        lock = getattr(self, "_cookie_snapshot_lock", None)
        if lock is None:
            lock = self._cookie_snapshot_lock = threading.Lock()
        snapshot_sources = getattr(self, "_cookie_snapshot_sources", {})
        with lock:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.debug("Could not remove private cookie snapshot %r: %s", path, exc)
            finally:
                files.discard(path)
                snapshot_sources.pop(path, None)


    def cleanup_temp_cookies(self) -> None:
        """Remove any tracked temp cookie copies. Safe to call repeatedly."""
        lock = getattr(self, "_cookie_snapshot_lock", None)
        if lock is None:
            lock = self._cookie_snapshot_lock = threading.Lock()
        snapshot_sources = getattr(self, "_cookie_snapshot_sources", {})
        with lock:
            for path in list(getattr(self, "_tmp_cookie_files", set())):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.debug("Could not remove temp cookies %r: %s", path, exc)
                finally:
                    self._tmp_cookie_files.discard(path)
                    snapshot_sources.pop(path, None)
