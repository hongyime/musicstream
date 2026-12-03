"""librespot logs a dropped-and-reconnected Spotify socket as CRITICAL; it is
benign (it reconnects within seconds, ~4/hour), so it must not read as an
error in errors.log (2026-12-03 soak)."""
from __future__ import annotations

import logging
import os

os.environ.setdefault("SKIP_BACKGROUND_STARTUP", "1")


def _emit(name: str, level: int, msg: str) -> list[logging.LogRecord]:
    seen: list[logging.LogRecord] = []

    class H(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    log = logging.getLogger(name)
    h = H()
    log.addHandler(h)
    try:
        log.log(level, msg)
    finally:
        log.removeHandler(h)
    return seen


def test_dropped_socket_is_demoted_to_warning() -> None:
    import src.daemon  # noqa: F401 — installs the filter

    (rec,) = _emit("Librespot:Session", logging.CRITICAL, "Failed reading packet! Failed to receive packet")
    assert rec.levelno == logging.WARNING and rec.levelname == "WARNING"


def test_other_librespot_criticals_are_untouched() -> None:
    import src.daemon  # noqa: F401

    (rec,) = _emit("Librespot:Session", logging.CRITICAL, "Something else broke")
    assert rec.levelno == logging.CRITICAL
