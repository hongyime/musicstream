"""P2.4 WebSocket smoke - /ws/health accepts connections without TestClient.

Starlette 0.27's TestClient passes ``app=`` to httpx.Client, which httpx 0.28
removed; driving the ASGI websocket scope keeps this version-independent.
"""
from __future__ import annotations

import asyncio
import base64
import os

os.environ.setdefault("SKIP_BACKGROUND_STARTUP", "1")

from src.daemon import app  # noqa: E402


def _run_ws(subprotocols: list[str]) -> list[dict]:
    sent: list[dict] = []
    state = {"connected": True}

    async def receive() -> dict:
        if state["connected"]:
            state["connected"] = False
            return {"type": "websocket.connect"}
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "websocket",
        "path": "/ws/health",
        "raw_path": b"/ws/health",
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "scheme": "ws",
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "subprotocols": subprotocols,
        "http_version": "1.1",
    }

    asyncio.run(app(scope, receive, send))
    return sent


def test_ws_health_connects_with_bearer_auth(monkeypatch) -> None:
    monkeypatch.setattr("src.daemon.DAEMON_API_TOKEN", "test-token")
    monkeypatch.setattr("src.core.config.DAEMON_API_TOKEN", "test-token")
    encoded = base64.urlsafe_b64encode(b"test-token").decode().rstrip("=")
    sent = _run_ws(["musicstream.v1", f"bearer.{encoded}"])

    assert any(
        m.get("type") == "websocket.accept"
        and m.get("subprotocol") == "musicstream.v1"
        for m in sent
    ), sent


def test_ws_health_rejects_missing_bearer_auth(monkeypatch) -> None:
    monkeypatch.setattr("src.daemon.DAEMON_API_TOKEN", "test-token")
    monkeypatch.setattr("src.core.config.DAEMON_API_TOKEN", "test-token")
    sent = _run_ws(["musicstream.v1"])

    assert not any(m.get("type") == "websocket.accept" for m in sent), sent
    assert any(m.get("type") == "websocket.close" for m in sent), sent


def test_ws_health_rejects_invalid_bearer_auth(monkeypatch) -> None:
    monkeypatch.setattr("src.daemon.DAEMON_API_TOKEN", "test-token")
    monkeypatch.setattr("src.core.config.DAEMON_API_TOKEN", "test-token")
    encoded = base64.urlsafe_b64encode(b"wrong-token").decode().rstrip("=")
    sent = _run_ws(["musicstream.v1", f"bearer.{encoded}"])

    assert not any(m.get("type") == "websocket.accept" for m in sent), sent
    assert any(m.get("type") == "websocket.close" for m in sent), sent
