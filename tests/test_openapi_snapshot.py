"""OpenAPI contract snapshot - breaking API shape changes must be deliberate."""
from __future__ import annotations

import json
import os

from syrupy.assertion import SnapshotAssertion

os.environ.setdefault("SKIP_BACKGROUND_STARTUP", "1")
os.environ.setdefault("DAEMON_API_TOKEN", "test-token")

from src.daemon import app  # noqa: E402


def test_openapi_schema_snapshot(snapshot: SnapshotAssertion) -> None:
    schema = app.openapi()
    # Normalize volatile fields to keep snapshot stable.
    schema = json.loads(json.dumps(schema, sort_keys=True))
    schema.get("info", {}).pop("version", None)
    assert schema == snapshot
