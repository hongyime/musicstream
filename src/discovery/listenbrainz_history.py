"""Explicit, bounded, read-only ListenBrainz history synchronization."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, ContextManager, Optional
from urllib.parse import quote

import requests
from sqlalchemy import or_
from sqlalchemy.orm import Session

from src.core.config import LISTENBRAINZ_USERNAME
from src.db import get_session
from src.discovery.listenbrainz import (
    CHALLENGE_BACKOFF_S,
    LB_REQUEST_EXCEPTIONS,
    is_browser_challenge,
    make_lb_session,
)
from src.models import ListenHistoryEvent, ListenHistorySyncRun, Track
from src.rate_limiter import (
    AdaptiveProviderLimiter,
    ServiceRateLimiter,
    get_adaptive_provider_limiter,
    get_shared_rate_limiter,
    ProviderThrottleError,
)

logger = logging.getLogger(__name__)

HISTORY_DAYS = 30
MAX_PAGE_SIZE = 1000
MAX_PAGES_PER_SYNC = 10
HTTP_TIMEOUT_SECONDS = 30
API_URL = "https://api.listenbrainz.org/1/user/{username}/listens"


class ListenBrainzHistoryError(RuntimeError):
    """Safe-to-store error code for a failed history import."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def create_sync_run(
    session: Session,
    now: Optional[datetime] = None,
) -> ListenHistorySyncRun:
    """Resume the latest partial run, or create a fresh bounded 30-day run.

    An ambiguous same-second boundary partial is the exception: its cursor
    can never advance past the tied second, so a fresh run supersedes it
    (the old row stays as evidence and its imported rows are kept/deduped).
    """
    now = now or _utcnow()
    latest = (
        session.query(ListenHistorySyncRun)
        .order_by(ListenHistorySyncRun.id.desc())
        .first()
    )
    if (
        latest is not None
        and latest.status == "partial"
        and latest.last_error != "timestamp_boundary_ambiguous"
    ):
        latest.status = "running"
        latest.last_error = None
        latest.completed_at = None
        latest.updated_at = now
        return latest

    run = ListenHistorySyncRun(
        status="running",
        cursor_max_ts=int(now.timestamp()) + 1,
        cutoff_ts=int((now - timedelta(days=HISTORY_DAYS)).timestamp()),
        started_at=now,
        updated_at=now,
    )
    session.add(run)
    session.flush()
    return run


class ListenBrainzHistoryImporter:
    """Fetch bounded pages and persist only normalized listen metadata."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], ContextManager[Session]] = get_session,
        http_session: Optional[requests.Session] = None,
        rate_limiter: Optional[ServiceRateLimiter] = None,
        adaptive_limiter: Optional[AdaptiveProviderLimiter] = None,
        username: Optional[str] = None,
        clock: Callable[[], datetime] = _utcnow,
        page_size: int = MAX_PAGE_SIZE,
        max_pages: int = MAX_PAGES_PER_SYNC,
    ) -> None:
        self._session_factory = session_factory
        self._http = http_session or make_lb_session()
        self._rate_limiter = rate_limiter or get_shared_rate_limiter()
        self._adaptive_limiter = adaptive_limiter or get_adaptive_provider_limiter()
        self._username = (username if username is not None else LISTENBRAINZ_USERNAME).strip()
        self._clock = clock
        self._page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
        self._max_pages = max(1, int(max_pages))

    def sync_run(self, run_id: int) -> dict[str, Any]:
        with self._session_factory() as session:
            run = session.get(ListenHistorySyncRun, run_id)
            if run is None:
                raise ListenBrainzHistoryError("sync_run_not_found")
            if run.status == "completed":
                return self._run_view(run)
            run.status = "running"
            run.completed_at = None
            run.last_error = None

        if not self._username:
            return self._finish_error(run_id, "username_not_configured")

        for _ in range(self._max_pages):
            with self._session_factory() as session:
                run = session.get(ListenHistorySyncRun, run_id)
                if run is None:
                    raise ListenBrainzHistoryError("sync_run_not_found")
                cursor = run.cursor_max_ts
                cutoff_ts = run.cutoff_ts

            try:
                listens = self._fetch_page(cursor)
                parsed = [self._parse_listen(raw) for raw in listens]
            except ListenBrainzHistoryError as exc:
                return self._finish_error(run_id, str(exc))
            if any(item["listened_at_ts"] >= cursor for item in parsed) or any(
                parsed[index]["listened_at_ts"] < parsed[index + 1]["listened_at_ts"]
                for index in range(len(parsed) - 1)
            ):
                return self._finish_error(run_id, "invalid_page_order")

            with self._session_factory() as session:
                run = session.get(ListenHistorySyncRun, run_id)
                if run is None:
                    raise ListenBrainzHistoryError("sync_run_not_found")
                run.pages_processed += 1
                imported = self._store_page(session, parsed, cutoff_ts)
                run.events_imported += imported

                if not parsed:
                    self._complete(session, run)
                    return self._run_view(run)

                oldest_ts = min(item["listened_at_ts"] for item in parsed)
                boundary_tie = (
                    len(listens) == self._page_size
                    and len(parsed) >= 2
                    and parsed[-1]["listened_at_ts"] == parsed[-2]["listened_at_ts"]
                )
                if boundary_tie:
                    run.status = "partial"
                    run.last_error = "timestamp_boundary_ambiguous"
                    run.updated_at = self._clock()
                    session.flush()
                    return self._run_view(run)

                run.cursor_max_ts = oldest_ts
                run.updated_at = self._clock()
                if len(listens) < self._page_size or oldest_ts < cutoff_ts:
                    self._complete(session, run)
                    return self._run_view(run)

        with self._session_factory() as session:
            run = session.get(ListenHistorySyncRun, run_id)
            if run is None:
                raise ListenBrainzHistoryError("sync_run_not_found")
            run.status = "partial"
            run.last_error = "page_limit_reached"
            run.updated_at = self._clock()
            return self._run_view(run)

    def _fetch_page(self, cursor: int) -> list[dict[str, Any]]:
        if not self._rate_limiter.is_healthy("listenbrainz"):
            raise ListenBrainzHistoryError("rate_limiter_open")
        url = API_URL.format(username=quote(self._username, safe=""))
        params = {"count": self._page_size, "max_ts": cursor}

        attempt = 0
        challenge_retries = 0
        while attempt < 3:
            if attempt:
                self._rate_limiter.wait("listenbrainz", attempt=attempt)
            try:
                response = self._adaptive_limiter.observe_call(
                    "listenbrainz",
                    self._http.get,
                    url,
                    params=params,
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
            except ProviderThrottleError as exc:
                raise ListenBrainzHistoryError("provider_throttled") from exc
            except LB_REQUEST_EXCEPTIONS as exc:
                self._rate_limiter.record_failure("listenbrainz")
                attempt += 1
                if attempt >= 3:
                    raise ListenBrainzHistoryError("network_error") from exc
                logger.warning("ListenBrainz history request failed; retry=%d", attempt)
                continue

            if response.status_code == 200:
                if is_browser_challenge(response):
                    if challenge_retries >= len(CHALLENGE_BACKOFF_S):
                        raise ListenBrainzHistoryError("browser_challenge")
                    delay = CHALLENGE_BACKOFF_S[challenge_retries]
                    challenge_retries += 1
                    logger.warning("ListenBrainz browser challenge; retry %d in %.0fs", challenge_retries, delay)
                    self._rate_limiter.wait("listenbrainz", attempt=attempt, retry_after=delay)
                    continue
                self._rate_limiter.record_success("listenbrainz")
                try:
                    payload = response.json().get("payload", {})
                    listens = payload.get("listens")
                except (AttributeError, TypeError, ValueError) as exc:
                    raise ListenBrainzHistoryError("invalid_response") from exc
                if not isinstance(listens, list):
                    raise ListenBrainzHistoryError("invalid_response")
                return listens

            self._rate_limiter.record_failure("listenbrainz")
            if response.status_code == 429:
                try:
                    retry_after = float(response.headers.get("Retry-After", 60))
                except (TypeError, ValueError):
                    retry_after = 60
                self._rate_limiter.wait(
                    "listenbrainz", attempt=attempt, retry_after=retry_after,
                )
                attempt += 1
                continue
            if response.status_code >= 500 and attempt < 2:
                attempt += 1
                continue
            raise ListenBrainzHistoryError(f"http_{response.status_code}")

        raise ListenBrainzHistoryError("request_retries_exhausted")

    @staticmethod
    def _parse_listen(raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ListenBrainzHistoryError("invalid_listen")
        try:
            timestamp = int(raw["listened_at"])
            metadata = raw["track_metadata"]
            if not isinstance(metadata, dict):
                raise TypeError
            track_name = metadata["track_name"]
            artist_name = metadata["artist_name"]
            if not isinstance(track_name, str) or not track_name.strip():
                raise TypeError
            if not isinstance(artist_name, str) or not artist_name.strip():
                raise TypeError
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ListenBrainzHistoryError("invalid_listen") from exc

        additional = metadata.get("additional_info")
        mapping = metadata.get("mbid_mapping")
        mbid = None
        if isinstance(additional, dict):
            mbid = additional.get("recording_mbid")
        if not mbid and isinstance(mapping, dict):
            mbid = mapping.get("recording_mbid")
        if not isinstance(mbid, str) or not mbid.strip():
            mbid = None

        release_name = metadata.get("release_name")
        if not isinstance(release_name, str):
            release_name = None
        # Key on normalized fields only: provider enrichment inside
        # additional_info must not duplicate the same listen on re-import.
        source_key = hashlib.sha256(
            json.dumps(
                {
                    "listened_at_ts": timestamp,
                    "recording_mbid": mbid,
                    "track_name": track_name.strip(),
                    "artist_name": artist_name.strip(),
                    "release_name": release_name.strip() if release_name else None,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        return {
            "source_event_key": source_key,
            "listened_at_ts": timestamp,
            "listened_at": datetime.fromtimestamp(timestamp, timezone.utc),
            "recording_mbid": mbid,
            "track_name": track_name.strip(),
            "artist_name": artist_name.strip(),
            "release_name": release_name.strip() if release_name else None,
        }

    @staticmethod
    def _store_page(
        session: Session,
        parsed: list[dict[str, Any]],
        cutoff_ts: int,
    ) -> int:
        rows = [item for item in parsed if item["listened_at_ts"] >= cutoff_ts]
        if not rows:
            return 0

        keys = [item["source_event_key"] for item in rows]
        existing = {
            row[0]
            for row in session.query(ListenHistoryEvent.source_event_key)
            .filter(ListenHistoryEvent.source_event_key.in_(keys))
            .all()
        }
        seen: set[str] = set(existing)
        new_rows = []
        for item in rows:
            event_key = item["source_event_key"]
            if event_key not in seen:
                new_rows.append(item)
                seen.add(event_key)
        if not new_rows:
            return 0

        mbids = {item["recording_mbid"] for item in new_rows if item["recording_mbid"]}
        tracks_by_mbid: dict[str, Track] = {}
        if mbids:
            tracks = (
                session.query(Track)
                .filter(or_(Track.mb_recording_id.in_(mbids), Track.spotify_uri.in_([f"mb:{mbid}" for mbid in mbids])))
                .order_by(Track.id)
                .all()
            )
            for track in tracks:
                if track.mb_recording_id:
                    tracks_by_mbid.setdefault(track.mb_recording_id, track)
                if track.spotify_uri.startswith("mb:"):
                    tracks_by_mbid.setdefault(track.spotify_uri[3:], track)

        session.add_all([
            ListenHistoryEvent(
                source_event_key=item["source_event_key"],
                listened_at=item["listened_at"],
                track_id=(
                    tracks_by_mbid[item["recording_mbid"]].id
                    if item["recording_mbid"] in tracks_by_mbid
                    else None
                ),
                recording_mbid=item["recording_mbid"],
                track_name=item["track_name"],
                artist_name=item["artist_name"],
                release_name=item["release_name"],
            )
            for item in new_rows
        ])
        return len(new_rows)

    def _complete(self, session: Session, run: ListenHistorySyncRun) -> None:
        retention_cutoff = self._clock() - timedelta(days=HISTORY_DAYS)
        session.query(ListenHistoryEvent).filter(
            ListenHistoryEvent.listened_at < retention_cutoff,
        ).delete(synchronize_session=False)
        run.status = "completed"
        run.last_error = None
        run.completed_at = self._clock()
        run.updated_at = run.completed_at
        session.flush()

    def _finish_error(self, run_id: int, code: str) -> dict[str, Any]:
        with self._session_factory() as session:
            run = session.get(ListenHistorySyncRun, run_id)
            if run is None:
                raise ListenBrainzHistoryError("sync_run_not_found")
            run.status = "partial" if run.pages_processed else "failed"
            run.last_error = code
            run.updated_at = self._clock()
            return self._run_view(run)

    @staticmethod
    def _run_view(run: ListenHistorySyncRun) -> dict[str, Any]:
        return {
            "run_id": run.id,
            "status": run.status,
            "pages_processed": run.pages_processed,
            "events_imported": run.events_imported,
            "last_error": run.last_error,
        }


def run_listenbrainz_history_sync(run_id: int) -> dict[str, Any]:
    """Background-job entry point."""
    from src.utils import wait_for_internet

    wait_for_internet(quiet=True)
    return ListenBrainzHistoryImporter().sync_run(run_id)
