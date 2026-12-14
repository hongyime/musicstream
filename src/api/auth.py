"""Daemon auth dependency: Bearer header OR HttpOnly session cookie (T4.1).

Behaviour:
  - DAEMON_DEV_NOAUTH=1        -> always allow (loopback dev only).
  - DAEMON_API_TOKEN unset     -> fail closed: 503 on protected routes.
  - Bearer header              -> curl/CLI path, unchanged semantics.
  - `session` cookie           -> browser path set by POST /auth/token.
    Cookie value is an HMAC-signed expiry (raw token never stored in the
    browser); rotating DAEMON_API_TOKEN invalidates every cookie at once.
    Cookie-authenticated mutations additionally require the custom
    header `X-Requested-With: fetch`, which cross-site forms cannot set
    (CSRF marker; SameSite=Lax is the second layer).
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets as _secrets
import time
from typing import Optional

from fastapi import Cookie, Header, HTTPException, Request, WebSocket

from src.core import config as _config


def _api_token() -> str | None:
    return _config.DAEMON_API_TOKEN

SESSION_COOKIE = "session"
SESSION_MAX_AGE_S = 30 * 24 * 3600

# Per-process login attempt timestamps (multi-worker wart: counters are
# per uvicorn worker; acceptable on loopback, documented in T4.1 spec).
_login_attempts: dict[str, list[float]] = {}


def _dev_noauth() -> bool:
    return os.environ.get("DAEMON_DEV_NOAUTH", "").lower() in ("1", "true", "yes", "on")


def make_session_cookie_value() -> str:
    """Signed expiring cookie value; the raw token never leaves the server."""
    token = _api_token() or ""
    exp = int(time.time()) + SESSION_MAX_AGE_S
    sig = hmac.new(token.encode(), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}:{sig}"


def session_cookie_valid(value: Optional[str]) -> bool:
    """Stateless HMAC check; valid on every uvicorn worker."""
    token = _api_token()
    if not value or not token or ":" not in value:
        return False
    exp_str, sig = value.split(":", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = hmac.new(token.encode(), exp_str.encode(), hashlib.sha256).hexdigest()
    return _secrets.compare_digest(sig, expected)


def _token_matches(presented: Optional[str]) -> bool:
    token = _api_token()
    return bool(presented and token and _secrets.compare_digest(presented, token))


def _bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip()


def request_is_authenticated(request: Request) -> bool:
    """Boolean probe for page routes that redirect instead of 401/403."""
    if _dev_noauth():
        return True
    if not _api_token():
        return False
    if _token_matches(_bearer_token(request.headers.get("authorization"))):
        return True
    return session_cookie_valid(request.cookies.get(SESSION_COOKIE))


def check_login_rate_limit(client_ip: str) -> bool:
    """True when another login attempt is allowed (max 5/minute/IP)."""
    now = time.monotonic()
    attempts = [t for t in _login_attempts.get(client_ip, []) if now - t < 60]
    _login_attempts[client_ip] = attempts
    return len(attempts) < 5


def record_login_attempt(client_ip: str) -> None:
    _login_attempts.setdefault(client_ip, []).append(time.monotonic())


def require_auth(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    session: Optional[str] = Cookie(default=None),
) -> None:
    """FastAPI dependency: enforce DAEMON_API_TOKEN (Bearer or cookie)."""
    if _dev_noauth():
        return
    if not _api_token():
        raise HTTPException(
            status_code=503,
            detail=(
                "DAEMON_API_TOKEN is not configured on the server. "
                "Set it in the daemon environment to enable protected API routes."
            ),
        )
    bearer = _bearer_token(authorization)
    if bearer is not None:
        if not _token_matches(bearer):
            raise HTTPException(status_code=403, detail="Invalid token")
        return
    if session is not None:
        if not session_cookie_valid(session):
            raise HTTPException(status_code=403, detail="Invalid token")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("x-requested-with") != "fetch":
                raise HTTPException(
                    status_code=403,
                    detail="Cookie-authenticated mutations require X-Requested-With: fetch",
                )
        return
    raise HTTPException(status_code=401, detail="Missing Authorization header")


def websocket_has_valid_token(websocket: WebSocket) -> bool:
    if _dev_noauth():
        return True
    token = _api_token()
    if not token:
        return False
    if session_cookie_valid(_session_cookie_value(websocket.headers.get("cookie", ""))):
        return True

    import base64
    import binascii

    for protocol in websocket.scope.get("subprotocols", []):
        if not protocol.startswith("bearer."):
            continue
        encoded = protocol.removeprefix("bearer.")
        encoded += "=" * (-len(encoded) % 4)
        try:
            presented = base64.b64decode(
                encoded, altchars=b"-_", validate=True,
            ).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if _secrets.compare_digest(presented, token):
            return True
    return False


def _session_cookie_value(cookie_header: str) -> Optional[str]:
    for part in cookie_header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == SESSION_COOKIE:
            return value
    return None
