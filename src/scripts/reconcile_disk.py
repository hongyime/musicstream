"""Reconcile the ``tracks`` table with audio files already on disk (CLI).

Thin wrapper over :func:`src.services.reconcile.reconcile_disk`, which streams
file-less tracks in keyset chunks (the old script loaded every such Track at
once — 1M+ ORM objects), verifies each candidate file (size, readable audio,
duration, tags) before linking it, and deletes only ``.orphan-*`` quarantine
copies that are byte-identical to the file beside them.

The same operation is exposed as ``POST /api/musicstream/reconcile-disk``.

Usage
-----
    # dry run (default): no file or DB changes, prints the report
    python -m src.scripts.reconcile_disk

    # apply
    python -m src.scripts.reconcile_disk --apply

    python -m src.scripts.reconcile_disk --media-root /media --apply
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.db import get_session, init_db  # noqa: E402
from src.services.reconcile import reconcile_disk  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--media-root", default=os.environ.get("MEDIA_DIR") or os.environ.get("MEDIA_DRIVE", "/media"))
    parser.add_argument("--apply", action="store_true", help="Commit changes (default: dry run).")
    parser.add_argument("--chunk-size", type=int, default=1000)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args()

    logging.basicConfig(level=getattr(logging, args.log_level),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    with get_session() as session:
        report = reconcile_disk(session, args.media_root, dry_run=not args.apply, chunk_size=args.chunk_size)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
