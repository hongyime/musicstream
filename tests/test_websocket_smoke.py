"""P2.4 WebSocket smoke - /ws/health accepts connections without TestClient.

Starlette 0.27's TestClient passes ``app=`` to httpx.Client, which httpx 0.28
removed; driving the ASGI websocket scope keeps this version-independent.
"""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("SKIP_BACKGROUND_STARTUP", "1")
os.environ.setdefault("DAEMON_API_TOKEN", "test-token")

from src.daemon import app  # noqa: E402


def test_ws_health_connects() -> None:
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
        "subprotocols": [],
        "http_version": "1.1",
    }

    asyncio.run(app(scope, receive, send))

    assert any(m.get("type") == "websocket.accept" for m in sent), sent
