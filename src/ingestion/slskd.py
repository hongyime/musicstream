"""ingestion/slskd.py — opt-in Soulseek fallback via an slskd sidecar (F2 spike).

NOT wired into the default tier chain. Plan gate: wire it in (behind
ENABLE_SLSKD=true and a Compose ``profiles: ["slskd"]`` service) only if an
isolated 256 MiB spike recovers >= 40% of 20 content-miss tracks.

Flow: search "<artist> <title>" → wait for the search to finish → pick an
audio file within ±5 s of the track (lossless first, then bitrate) → enqueue
→ poll the transfer → return the downloaded path. Every failure or timeout
returns None so the caller just moves on.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import PureWindowsPath
from typing import Any, Optional, Protocol

import requests

logger = logging.getLogger(__name__)

_AUDIO_EXTS = {".flac": 0, ".mp3": 1, ".m4a": 2, ".ogg": 2, ".opus": 2}
_DURATION_TOLERANCE_S = 5.0


def slskd_enabled() -> bool:
    return os.environ.get("ENABLE_SLSKD", "false").strip().lower() in {"1", "true", "yes", "on"}


class SlskdClientProtocol(Protocol):
    def start_search(self, text: str) -> str: ...
    def search_complete(self, search_id: str) -> bool: ...
    def search_responses(self, search_id: str) -> list[dict[str, Any]]: ...
    def enqueue(self, username: str, filename: str, size: int) -> None: ...
    def transfer_state(self, username: str, filename: str) -> Optional[str]: ...


class SlskdHttpClient:
    """Minimal slskd REST v0 client (X-API-Key auth)."""

    def __init__(self, base_url: str, api_key: str, timeout: float = 15.0) -> None:
        self._base = base_url.rstrip("/") + "/api/v0"
        self._http = requests.Session()
        self._http.headers["X-API-Key"] = api_key
        self._timeout = timeout

    def start_search(self, text: str) -> str:
        import uuid
        search_id = str(uuid.uuid4())
        resp = self._http.post(f"{self._base}/searches", json={"id": search_id, "searchText": text},
                               timeout=self._timeout)
        resp.raise_for_status()
        return search_id

    def search_complete(self, search_id: str) -> bool:
        resp = self._http.get(f"{self._base}/searches/{search_id}", timeout=self._timeout)
        resp.raise_for_status()
        return bool(resp.json().get("isComplete"))

    def search_responses(self, search_id: str) -> list[dict[str, Any]]:
        resp = self._http.get(f"{self._base}/searches/{search_id}/responses", timeout=self._timeout)
        resp.raise_for_status()
        return resp.json() or []

    def enqueue(self, username: str, filename: str, size: int) -> None:
        resp = self._http.post(f"{self._base}/transfers/downloads/{username}",
                               json=[{"filename": filename, "size": size}], timeout=self._timeout)
        resp.raise_for_status()

    def transfer_state(self, username: str, filename: str) -> Optional[str]:
        resp = self._http.get(f"{self._base}/transfers/downloads/{username}", timeout=self._timeout)
        resp.raise_for_status()
        for directory in (resp.json() or {}).get("directories", []):
            for f in directory.get("files", []):
                if f.get("filename") == filename:
                    return f.get("state")
        return None


class SlskdTier:
    def __init__(
        self,
        client: Optional[SlskdClientProtocol] = None,
        *,
        enabled: Optional[bool] = None,
        downloads_dir: Optional[str] = None,
        search_timeout_s: float = 30.0,
        transfer_timeout_s: float = 300.0,
        poll_s: float = 2.0,
    ) -> None:
        self._enabled = slskd_enabled() if enabled is None else enabled
        self._client = client
        self._downloads_dir = downloads_dir or os.environ.get("SLSKD_DOWNLOADS_DIR", "/slskd/downloads")
        self._search_timeout_s = search_timeout_s
        self._transfer_timeout_s = transfer_timeout_s
        self._poll_s = poll_s

    def _get_client(self) -> SlskdClientProtocol:
        if self._client is None:
            self._client = SlskdHttpClient(
                os.environ.get("SLSKD_URL", "http://slskd:5030"), os.environ.get("SLSKD_API_KEY", ""),
            )
        return self._client

    def fetch(self, track: Any) -> Optional[str]:
        if not self._enabled:
            return None
        try:
            return self._fetch(track)
        except Exception as exc:  # noqa: BLE001 — a fallback tier never raises
            logger.info("slskd fallback failed for track %s: %s", getattr(track, "id", "?"), exc)
            return None

    def _wait(self, done, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while True:
            if done():
                return True
            if time.monotonic() >= deadline:
                return False
            if self._poll_s:
                time.sleep(self._poll_s)

    def _fetch(self, track: Any) -> Optional[str]:
        client = self._get_client()
        search_id = client.start_search(f"{track.artist} {track.title}")
        self._wait(lambda: client.search_complete(search_id), self._search_timeout_s)
        best = self._pick(client.search_responses(search_id), track)
        if best is None:
            return None
        username, file = best
        client.enqueue(username, file["filename"], int(file.get("size") or 0))

        state = {"value": ""}

        def finished() -> bool:
            state["value"] = client.transfer_state(username, file["filename"]) or ""
            return state["value"].startswith("Completed")

        if not self._wait(finished, self._transfer_timeout_s) or "Succeeded" not in state["value"]:
            logger.info("slskd transfer for track %s ended as %r", getattr(track, "id", "?"), state["value"])
            return None
        local = os.path.join(self._downloads_dir, PureWindowsPath(file["filename"]).name)
        return local if os.path.isfile(local) else None

    @staticmethod
    def _pick(responses: list[dict[str, Any]], track: Any) -> Optional[tuple[str, dict[str, Any]]]:
        expected = (track.duration_ms or 0) / 1000.0
        scored = []
        for resp in responses or []:
            for f in resp.get("files") or []:
                ext = PureWindowsPath(f.get("filename") or "").suffix.lower()
                if ext not in _AUDIO_EXTS or f.get("length") is None or not track.duration_ms:
                    continue
                if abs(float(f["length"]) - expected) > _DURATION_TOLERANCE_S:
                    continue
                if resp.get("username"):
                    scored.append(((_AUDIO_EXTS[ext], -(f.get("bitRate") or 0)), str(resp["username"]), f))
        if not scored:
            return None
        scored.sort(key=lambda s: s[0])
        _, username, f = scored[0]
        return username, f
