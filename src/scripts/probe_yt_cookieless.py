"""F1 spike: does YouTube extraction work WITHOUT cookies.txt (bgutil PO tokens only)?

Read-only probe. For each video ID it runs ``extract_info(download=False)``
twice — with the cookie file and without — using the daemon's player-client /
PO-token settings, and prints a JSON report:

    {total, with_cookies_ok, without_cookies_ok, with_cookies_bot_challenges,
     without_cookies_bot_challenges, format_differences, per_video: [...]}

Nothing is downloaded and no file, DB row, Compose file or service changes.
Self-contained (only yt-dlp) so it can be piped into the running daemon
container, which is the only place the bgutil sidecar is reachable:

    docker exec -i musicstream-daemon python - --ids-file /tmp/ids.txt < src/scripts/probe_yt_cookieless.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Any, Callable, Optional, Sequence

_VID_RE = re.compile(r"vid=([A-Za-z0-9_-]{11})")
_BOT_MARKERS = ("not a bot", "sign in to confirm", "confirm you're not a bot", "confirm you’re not a bot")

Extract = Callable[[str, Optional[str]], Any]


def video_ids_from_logs(paths: Sequence[str], limit: int = 50) -> list[str]:
    seen: list[str] = []
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    for vid in _VID_RE.findall(line):
                        if vid not in seen:
                            seen.append(vid)
                            if len(seen) >= limit:
                                return seen
        except OSError:
            continue
    return seen


def _extract(video_id: str, cookiefile: Optional[str]) -> Any:
    import yt_dlp

    args: dict[str, dict[str, list[str]]] = {"youtube": {"player_client": ["web", "mweb"]}}
    pot = os.environ.get("YTDLP_POT_PROVIDER_URL", "").strip()
    if pot:
        args["youtubepot-bgutilhttp"] = {"base_url": [pot]}
    opts: dict[str, Any] = {
        "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
        "extractor_args": args, "remote_components": ["ejs:github"],
    }
    snapshot = None
    if cookiefile:
        # yt-dlp saves its cookie jar back to ``cookiefile`` on close; probe a
        # throwaway copy so the live cookies.txt is never rewritten.
        import shutil
        import tempfile
        fd, snapshot = tempfile.mkstemp(prefix="probe-cookies-", suffix=".txt")
        os.close(fd)
        shutil.copyfile(cookiefile, snapshot)
        opts["cookiefile"] = snapshot
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    finally:
        if snapshot:
            os.unlink(snapshot)


def _best_audio(info: Any) -> Optional[str]:
    formats = [f for f in (info or {}).get("formats") or [] if f.get("vcodec") == "none"]
    if not formats:
        return None
    best = max(formats, key=lambda f: (f.get("abr") or 0, f.get("format_id") or ""))
    return best.get("format_id")


def _attempt(extract: Extract, video_id: str, cookiefile: Optional[str]) -> dict[str, Any]:
    try:
        return {"ok": True, "bot": False, "best_audio": _best_audio(extract(video_id, cookiefile))}
    except Exception as exc:  # noqa: BLE001 — every failure is a data point
        text = str(exc).lower()
        return {"ok": False, "bot": any(m in text for m in _BOT_MARKERS), "error": str(exc)[:160]}


def run_probe(video_ids: Sequence[str], cookiefile: Optional[str], *,
              extract: Extract = _extract, gap_s: float = 3.0) -> dict[str, Any]:
    per_video: list[dict[str, Any]] = []
    for i, vid in enumerate(video_ids):
        if i and gap_s:
            time.sleep(gap_s)
        with_c = _attempt(extract, vid, cookiefile) if cookiefile else {"ok": False, "bot": False, "error": "no cookie file"}
        if gap_s:
            time.sleep(gap_s)
        without_c = _attempt(extract, vid, None)
        per_video.append({"id": vid, "with_cookies": with_c, "without_cookies": without_c})
    return {
        "total": len(per_video),
        "with_cookies_ok": sum(v["with_cookies"]["ok"] for v in per_video),
        "without_cookies_ok": sum(v["without_cookies"]["ok"] for v in per_video),
        "with_cookies_bot_challenges": sum(v["with_cookies"]["bot"] for v in per_video),
        "without_cookies_bot_challenges": sum(v["without_cookies"]["bot"] for v in per_video),
        "format_differences": sum(
            (v["with_cookies"]["ok"], v["with_cookies"].get("best_audio"))
            != (v["without_cookies"]["ok"], v["without_cookies"].get("best_audio"))
            for v in per_video
        ),
        "per_video": per_video,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ids-file", help="One video ID per line.")
    parser.add_argument("--logs", nargs="*", default=["logs/errors.log"], help="Logs to mine for vid=... IDs.")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--cookies", default=os.environ.get("YTDLP_COOKIES", "cookies.txt"))
    parser.add_argument("--gap", type=float, default=3.0, help="Seconds between requests.")
    args = parser.parse_args(argv)

    if args.ids_file:
        with open(args.ids_file, encoding="utf-8") as fh:
            ids = [line.strip() for line in fh if line.strip()][: args.limit]
    else:
        ids = video_ids_from_logs(args.logs, args.limit)
    cookiefile = args.cookies if args.cookies and os.path.isfile(args.cookies) else None
    report = run_probe(ids, cookiefile, extract=_extract, gap_s=args.gap)
    json.dump(report, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
