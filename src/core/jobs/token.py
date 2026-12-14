import os
import time
from datetime import datetime, timezone
from pathlib import Path

from src.core.config import (
    LOG_DIR,
)

from src.core.jobs._common import logger

def _spotify_token_alert_state_path():

    return Path(os.environ.get("SPOTIFY_TOKEN_ALERT_STATE_PATH", str(LOG_DIR / "spotify_token_alert_state.json")))


def _read_spotify_token_alert_state() -> dict:
    import json

    path = _spotify_token_alert_state_path()
    try:
        if not path.exists():
            return {}
        with path.open(encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _write_spotify_token_alert_state(state: dict) -> None:
    import json
    import tempfile

    path = _spotify_token_alert_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True)
        os.replace(tmp_path, path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _handle_spotify_token_probe_result(result: dict, *, context: str) -> None:
    """Alert once per degraded Spotify refresh-token episode."""
    degraded = bool(result.get("degraded"))
    state = _read_spotify_token_alert_state()
    active = bool(state.get("active"))

    if degraded:
        if active:
            return
        detail = (
            f"context={context}; present={result.get('present')}; "
            f"hours_left={result.get('hours_left')}; refreshed={result.get('refreshed')}"
        )
        try:
            from src.services.notify import notify_failure
            notify_failure("Spotify refresh token needs login", detail=detail)
        except Exception as exc:
            logger.debug("spotify-token webhook skipped: %s", exc)
        _write_spotify_token_alert_state(
            {
                "active": True,
                "first_seen_at": datetime.now(timezone.utc).isoformat(),
                "last_context": context,
            }
        )
        return

    if active:
        state["active"] = False
        state["resolved_at"] = datetime.now(timezone.utc).isoformat()
        state["last_context"] = context
        _write_spotify_token_alert_state(state)


def probe_spotify_token() -> None:
    """§W3 T18/V13 hourly early-warning: refresh-or-alert on near-expiry.

    Scheduled hourly in the daemon; also safe to call manually.
    """
    try:
        from src.ingestion.spotify_auth import probe_token
        result = probe_token(refresher=_default_token_refresher)
        _handle_spotify_token_probe_result(result, context="hourly_probe")
        if result.get("degraded"):
            logger.warning("[TOKEN_WARN] degraded token state: %s", result)
        else:
            logger.debug("Token probe healthy: %s", result)
    except Exception as exc:
        logger.warning("Spotify token probe failed: %s", exc)


def refresh_spotify_token_if_expired(max_age_hours: float = 0) -> dict:
    """Refresh the Spotify cache when missing, expired, or below a caller threshold.

    This is the startup/request-path companion to the hourly early-warning
    probe. It prevents a reboot from running Spotify sync against an expired
    cache, without refreshing on every dashboard status poll.
    """
    try:
        from src.ingestion.spotify_auth import probe_token
        result = probe_token(refresher=_default_token_refresher, max_age_hours=max_age_hours)
        _handle_spotify_token_probe_result(result, context="freshness_probe")
        if result.get("refreshed"):
            logger.info("Spotify token cache refreshed by freshness probe.")
        elif result.get("degraded"):
            logger.warning("[TOKEN_WARN] Spotify token refresh failed during freshness probe: %s", result)
        return result
    except Exception as exc:
        logger.warning("Spotify token freshness-refresh probe failed: %s", exc)
        result = {"present": False, "hours_left": None, "degraded": True, "refreshed": False}
        _handle_spotify_token_probe_result(result, context="freshness_probe_exception")
        return result


def _default_token_refresher() -> bool:
    """Silent Spotify token refresh via the token endpoint.

    The cached token may originate from EITHER a PKCE (public) or an
    authorization-code (confidential) app: Spotify rejects a secretless
    refresh for confidential clients with invalid_request/400. Send
    client_secret whenever one is configured. Rewrites the cache
    atomically and honors Spotify's optional refresh-token rotation.
    """
    import json
    import os
    import tempfile

    import requests
    from src.rate_limiter import get_adaptive_provider_limiter

    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()

    client_id = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
    if not client_id:
        return False
    cache_path = os.environ.get("SPOTIFY_TOKEN_CACHE", "./spotify_token.json")
    if cache_path == "/app/spotify_token.json":
        cache_path = "./spotify_token.json"

    try:
        with open(cache_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return False
    refresh_token = data.get("refresh_token")
    if not refresh_token:
        return False

    try:
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
        if client_secret:  # confidential-client tokens REQUIRE the secret on refresh
            payload["client_secret"] = client_secret
        resp = get_adaptive_provider_limiter().observe_call(
            "spotify_api",
            requests.post,
            "https://accounts.spotify.com/api/token",
            data=payload,
            timeout=15,
        )
    except requests.RequestException:
        return False
    if resp.status_code != 200:
        logger.warning("Spotify token refresh HTTP %d", resp.status_code)
        return False

    tok = resp.json()
    data["access_token"] = tok.get("access_token")
    data["expires_at"] = int(time.time()) + int(tok.get("expires_in", 3600))
    if tok.get("scope"):
        data["scope"] = tok["scope"]
    if tok.get("refresh_token"):  # rotation - always keep the newest
        data["refresh_token"] = tok["refresh_token"]

    # Write to tmp first, then COPY IN PLACE. os.replace/atomic-rename would
    # swap the inode, which silently desynchronises single-file Docker bind
    # mounts (container keeps reading the stale pre-rename file). copyfile
    # truncates+writes the SAME inode, so host and container stay in lockstep
    # and concurrent readers never see a half-file (worst case: one partial
    # read between truncate and flush — same risk profile as spotipy's own
    # CacheFileHandler, which writes in-place too).
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(cache_path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        import shutil
        shutil.copyfile(tmp_path, cache_path)
    except OSError:
        return False
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    return True
# ── Run Recording ─────────────────────────────────────────────────────────────
