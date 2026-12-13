import os
from pathlib import Path

# ── Paths ─────────────────────────────────────────────────────────────────────

BASE_DIR = Path(__file__).resolve().parent.parent.parent
# LOG_DIR is overridable so pytest (tests/conftest.py) and ad-hoc tools never
# append to the production logs/ directory, which the daemon bind-mounts.
LOG_DIR = Path(os.environ.get("LOG_DIR") or (BASE_DIR / "logs"))
BACKUP_DIR = BASE_DIR / "backups"
MEDIA_DIR = Path(os.environ.get("MEDIA_DIR", "/media"))

# ── Logging ───────────────────────────────────────────────────────────────────

MAX_LOG_BYTES = 5 * 1024 * 1024   # 5 MB
BACKUP_COUNT = 3

# ── Backups ───────────────────────────────────────────────────────────────────

try:
    # This is a soft total-count target; required restore points can exceed it.
    BACKUP_KEEP_COUNT = max(1, int(os.environ.get("BACKUP_KEEP_COUNT", "2")))
except ValueError:
    BACKUP_KEEP_COUNT = 2

try:
    BACKUP_RETENTION_DAYS = max(14, int(os.environ.get("BACKUP_RETENTION_DAYS", "14")))
except ValueError:
    BACKUP_RETENTION_DAYS = 14

try:
    DOWNLOAD_ATTEMPT_RETENTION_DAYS = max(1, int(os.environ.get("DOWNLOAD_ATTEMPT_RETENTION_DAYS", "30")))
except ValueError:
    DOWNLOAD_ATTEMPT_RETENTION_DAYS = 30

try:
    DOWNLOAD_PIPELINE_MAX_SECONDS = min(
        3 * 60 * 60,
        max(1, int(os.environ.get("DOWNLOAD_PIPELINE_MAX_SECONDS", str(3 * 60 * 60)))),
    )
except ValueError:
    DOWNLOAD_PIPELINE_MAX_SECONDS = 3 * 60 * 60

try:
    DOWNLOAD_PIPELINE_MAX_TRACKS = max(
        0, int(os.environ.get("DOWNLOAD_PIPELINE_MAX_TRACKS", "0")),
    )
except ValueError:
    DOWNLOAD_PIPELINE_MAX_TRACKS = 0

# Require consecutive stale observations before alerting or automatic recovery.
DOWNLOAD_PROGRESS_STALE_CHECKS_REQUIRED = 2

# ── Scheduler ─────────────────────────────────────────────────────────────────

TIMEZONE = "Asia/Singapore"
try:
    ORPHAN_INVENTORY_INTERVAL_DAYS = max(
        1, int(os.environ.get("ORPHAN_INVENTORY_INTERVAL_DAYS", "7"))
    )
except ValueError:
    ORPHAN_INVENTORY_INTERVAL_DAYS = 7

# ── Spotify ───────────────────────────────────────────────────────────────────

SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_TOKEN_CACHE = os.environ.get("SPOTIFY_TOKEN_CACHE", "/app/spotify_token.json")
SPOTIFY_HTTP_TIMEOUT_SECONDS = 15
LISTENBRAINZ_USERNAME = os.environ.get("LISTENBRAINZ_USERNAME", "").strip()

# ── App ───────────────────────────────────────────────────────────────────────

DISABLE_DOWNLOADS = os.environ.get("DISABLE_DOWNLOADS", "").lower() in ("1", "true", "yes", "on")
MAX_CONCURRENT_WORKERS = int(os.environ.get("MAX_CONCURRENT_WORKERS", "4"))
DAEMON_API_TOKEN = os.environ.get("DAEMON_API_TOKEN") or None

# ── Wave 3 (SPEC.md §W3) ───────────────────────────────────────────────────────

# Final stored audio format: 'mp3_320' (FLAC sources transcoded down) or 'flac'.
QUALITY_CUTOFF = os.environ.get("QUALITY_CUTOFF", "mp3_320").strip().lower()
KEEP_FLAC_MASTER = os.environ.get("KEEP_FLAC_MASTER", "").lower() in ("1", "true", "yes", "on")
PLAYLISTS_EXPORT_DIR = os.environ.get("PLAYLISTS_EXPORT_DIR") or None
# Container→host path mapping for m3u exports (DB stores container paths like /media/...).
EXTERNAL_MEDIA_DRIVE = os.environ.get("EXTERNAL_MEDIA_DRIVE") or None

# Notifications (T17). WEBHOOK_URL empty ⇒ notifier disabled entirely.
WEBHOOK_URL = os.environ.get("WEBHOOK_URL") or None
NOTIFY_ON = os.environ.get("NOTIFY_ON", "failures").strip().lower()

# Auto-block after this many consecutive failed full-chain download passes (T14).
AUTO_BLOCK_THRESHOLD = int(os.environ.get("AUTO_BLOCK_THRESHOLD", "6"))

# Spotify token early-warning window in hours (T18).
TOKEN_WARN_HOURS = float(os.environ.get("TOKEN_WARN_HOURS", "48"))

# Max tracks requeued per upgrade-pass run (§W3 T20) — trickle, don't stampede.
UPGRADE_PASS_LIMIT = int(os.environ.get("UPGRADE_PASS_LIMIT", "500"))
