#!/usr/bin/env python3
"""Fail if secret files are group/world-readable (T0.2).

Checks the git-ignored credential files the daemon bind-mounts. Missing
files are reported as SKIP (dev checkouts may not have all of them);
world-readable files always FAIL, group-readable WARN.
Exit: 0 = ok/warn-only, 1 = any world-readable secret present.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

SECRET_FILES = [
    ".env",
    "cookies.txt",
    "spotify_token.json",
    "data/librespot_credentials.json",
]


def check(root: Path) -> int:
    failures = 0
    for rel in SECRET_FILES:
        path = root / rel
        if not path.exists():
            print(f"SKIP {rel} (absent)")
            continue
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & 0o007:  # any "other" permission bit
            print(f"FAIL {rel} world-readable (mode {mode:o})")
            failures += 1
        elif mode & stat.S_IRGRP:
            print(f"WARN {rel} group-readable (mode {mode:o})")
        else:
            print(f"PASS {rel} (mode {mode:o})")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(check(Path(__file__).resolve().parent.parent))
