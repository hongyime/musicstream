# musicstream — Operations Runbook

Recovery and operations guide for the musicstream daemon. This is a **deterministic
ETL music-acquisition pipeline** — there is no LLM/inference/agent layer. Its value
is being debuggable and predictable.

> Host: Windows + Docker Desktop (WSL2). Operate from **Git Bash / MSYS** (POSIX
> shell), not PowerShell. `source scripts/dev_helpers.sh` for `dexec`/`dlog`/`dreload`/`dhealth`.

---

## 1. System shape

| Piece | Detail |
|---|---|
| Daemon | FastAPI + APScheduler, single process, `uvicorn --workers 1` (LOAD-BEARING) |
| Container | `musicstream-daemon` — API on **port 9079** |
| Database | PostgreSQL 16 — `musicstream-postgres` (db/user/name all `musicstream`, port 5432) |
| Compose | `docker-compose.yml` (prod) + `docker-compose.override.yml` (dev bind-mounts, gitignored) |

**`--workers 1` is required** — scheduler, WebSocket manager, circuit breaker, and the
librespot session/semaphores are in-process singletons. Multiple workers double-register
cron jobs and break librespot single-flight (which locks the Spotify account 1–2h).

### Where state lives
- **Postgres volume** `postgres_data` — tracks, sources, download_attempts, daemon_runs, lb_recommendations (the source of truth).
- **`./data`** — librespot credential blob, throttle state. **`./logs`** — `musicstream.log`, `errors.log`. **`./backups`** — `pg_dump` snapshots (newest plus newest verified, at most two).
- **Media drive** (`EXTERNAL_MEDIA_DRIVE` → `/media`) — the FLAC/MP3 files.
- Credentials: `.env`, `cookies.txt`, `spotify_token.json`, `data/librespot_credentials.json` (all gitignored; entrypoint enforces `0600`).

---

## 2. Deploying code changes

```bash
# CODE-ONLY change under src/ or migrations/ (bind-mounted in dev) — ~5s, NO rebuild:
docker compose up -d --force-recreate daemon      # or: dreload

# requirements.txt / Dockerfile.daemon / docker-entrypoint.sh change — REBUILD (~5 min):
docker compose build daemon && docker compose up -d daemon
```
Migrations run automatically on boot (`run_migrations()` → `alembic upgrade head`).

In-container Alembic CLI (status/downgrade/autogenerate):
```bash
docker exec musicstream-daemon sh -c 'cd /app && alembic current'   # -> 0003 (head)
```

### Required downloader release canary

Before normal queue processing after a daemon image release:

1. Confirm the publish workflow passed **Verify pinned yt-dlp version in production image**; it compares the installed package in the built image with the exact `requirements.txt` pin.
2. Set `DOWNLOAD_PIPELINE_MAX_TRACKS=5` in the host `.env`, then recreate only the daemon so it receives the cap:
   ```bash
   docker compose up -d --force-recreate daemon
   ```
3. Review one complete pipeline pass in daemon logs and `daemon_runs`. Pass only when the pass stayed within five tracks, every attempted canary track downloaded successfully, no canary claim remains stuck, and daemon health is good. If fewer than five tracks were eligible, keep the cap and complete a later canary pass before approving.
4. Only after an explicit operator pass, set `DOWNLOAD_PIPELINE_MAX_TRACKS=0` and recreate the daemon again. Zero removes the track-count cap; the three-hour time limit remains. If the canary fails or is inconclusive, leave the cap at five and investigate before continuing.

### Minimal pages validation

The dashboard is server-rendered (`src/api/pages.py`); there is no frontend build. Page behaviour (login redirect, cookie, CSRF guard, ops grid) is covered by `tests/test_integration_endpoints.py` - run the backend suite only.

---

## 3. Health & status

The Compose stack binds daemon port 9079 to loopback by default. Only `/health`
is public; deep health and operational data endpoints require the bearer token.
For remote access, use a trusted tunnel or authenticated proxy rather than
publishing the daemon port on all network interfaces.

```bash
TOKEN=$(grep -E '^DAEMON_API_TOKEN=' .env | cut -d= -f2-)
curl http://localhost:9079/health                       # shallow: DB only (Docker healthcheck) -> {"status":"ok"}
curl -H "Authorization: Bearer $TOKEN" http://localhost:9079/health/deep                  # DB + scheduler.running + last-run age; 503 if degraded
curl -H "Authorization: Bearer $TOKEN" http://localhost:9079/api/musicstream/stats        # totals: pending/downloaded/failed/active
curl -H "Authorization: Bearer $TOKEN" http://localhost:9079/api/musicstream/burn-rate    # downloads/hr + projected ETA
curl -H "Authorization: Bearer $TOKEN" http://localhost:9079/api/musicstream/metrics      # per-tier success/fail rates
curl -H "Authorization: Bearer $TOKEN" "http://localhost:9079/api/musicstream/tracks?status=downloading&limit=20"  # active rows
```
> `/health/deep` can report `degraded` before startup step 3 starts APScheduler.
> The scheduler starts before the later startup sync and download pipeline; tune
> the run-age window via `DEEP_HEALTH_MAX_RUN_AGE_S` if startup takes unusually long.

### Monitoring SQL/API checks

Use these during speed tests, stuck-row cleanup, and incident review. They are read-only.

```bash
# Progress by status:
docker exec musicstream-postgres psql -U musicstream -d musicstream \
  -c "SELECT status, count(*) FROM tracks GROUP BY status ORDER BY status;"

# Overall progress percentage:
docker exec musicstream-postgres psql -U musicstream -d musicstream \
  -c "SELECT count(*) AS total,
             count(*) FILTER (WHERE status='downloaded') AS downloaded,
             count(*) FILTER (WHERE status='pending') AS pending,
             count(*) FILTER (WHERE status='downloading') AS active,
             round(100.0 * count(*) FILTER (WHERE status='downloaded') / nullif(count(*), 0), 2) AS progress_pct
      FROM tracks;"

# Stale active rows. A row whose heartbeat is older than 30min with file_path IS NULL is a cleanup candidate:
docker exec musicstream-postgres psql -U musicstream -d musicstream \
  -c "SELECT id, title, artist, download_method, claimed_at, heartbeat_at, updated_at, claim_owner, file_path
      FROM tracks
      WHERE status='downloading'
        AND COALESCE(heartbeat_at, updated_at) < now() - interval '30 minutes'
        AND file_path IS NULL
      ORDER BY COALESCE(heartbeat_at, updated_at) ASC;"

# Throughput from successful attempts:
docker exec musicstream-postgres psql -U musicstream -d musicstream \
  -c "SELECT count(*) FILTER (WHERE success AND attempted_at > now() - interval '1 hour') AS success_1h,
             count(*) FILTER (WHERE success AND attempted_at > now() - interval '24 hours') AS success_24h
      FROM download_attempts;"

# Per-tier attempts in the last 24h:
docker exec musicstream-postgres psql -U musicstream -d musicstream \
  -c "SELECT method,
             count(*) FILTER (WHERE success) AS success,
             count(*) FILTER (WHERE NOT success) AS fail,
             count(*) AS total,
             max(attempted_at) AS last_attempt
      FROM download_attempts
      WHERE attempted_at > now() - interval '24 hours'
      GROUP BY method
      ORDER BY total DESC;"
```

Mutating endpoints require `Authorization: Bearer $DAEMON_API_TOKEN` (from `.env`):
```bash
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:9079/api/musicstream/sync
# also: /integrity, /full-backfill, /saved-albums-sync, /followed-artists-sync,
#       /liked-artists-expand?batch=N, /tracks/reset-failed, /backup

# Maintenance defaults to dry run. `cleanup-orphans` inventories unreferenced
# managed audio and missing DB references; `cleanup-invalid-tracks` inventories
# validation-marked rows. Set dry_run=false only after reviewing the result:
# old (24h+) unreferenced regular audio under MEDIA_DIR may be deleted, missing
# unblocked references are requeued, and validation-marked invalid rows are
# removed. Paths outside MEDIA_DIR are preserved and reported.
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://localhost:9079/admin/cleanup-orphans?dry_run=true"
```

---

## 4. Download tier ladder

T0 librespot (Spotify Premium, single-flight, serial pre-sweep) → T1 SpotiFLAC (lossless)
→ T2 yt-dlp+ytmusicapi → (T3 retired) → T4 yt-dlp YouTube → T5 yt-dlp SoundCloud.
T0 is an isolated serial pre-sweep; T1/T2/T3/T4/T5 run in a `MAX_CONCURRENT_WORKERS` ThreadPool.
A track is marked `failed` after `_GIVE_UP_THRESHOLD` (20) failed attempts (tracked in `tracks.attempt_count`).

### YouTube cookie refresh

The host user service `musicstream-youtube-chrome.service` owns a dedicated Chrome
profile and a loopback-only CDP endpoint at `127.0.0.1:9224`; it is separate from
all other project browsers. After signing into the intended YouTube Premium account
in that profile, enable `musicstream-youtube-cookie-sync.timer` to refresh
`cookies.txt` every 15 minutes. Check it with:

```bash
systemctl --user status musicstream-youtube-cookie-sync.service
systemctl --user list-timers musicstream-youtube-cookie-sync.timer
```

The browser must remain signed in to YouTube Premium. CDP exports the current session;
it cannot complete a future Google login or 2FA prompt. Never expose the CDP port beyond
loopback or copy `cookies.txt` into chat. The browser disables extensions because cookie
export needs only the YouTube tab; the sync service retries a failed export after 30 seconds,
so the daily 04:00 SGT browser recycle keeps the last known-good cookie snapshot until CDP is back.

#### YouTube cookie setup (REQUIRED for Tier 2/4)

**If this timer is not installed, YouTube downloads will fail with bot_challenge after
cookies expire (~24-48 hours). This is a common oversight — verify setup on every deployment.**

**Setup steps (one-time, on each Linux production host):**

1. Start the dedicated Chrome profile and sign into YouTube:
   ```bash
   # Install the Chrome service (user-level)
   systemctl --user link ~/Projects/musicstream/systemd/musicstream-youtube-chrome.service
   systemctl --user enable --now musicstream-youtube-chrome.service
   
   # Chrome opens automatically. Sign into YouTube Premium in that window.
   # The profile is at ~/.config/musicstream-youtube-cdp/
   ```

2. Install the cookie sync timer:
   ```bash
   # Install the sync service and timer (system-level, runs as bryan)
   sudo systemctl link ~/Projects/musicstream/systemd/musicstream-youtube-cookie-sync.service
   sudo systemctl link ~/Projects/musicstream/systemd/musicstream-youtube-cookie-sync.timer
   sudo systemctl daemon-reload
   sudo systemctl enable --now musicstream-youtube-cookie-sync.timer
   ```

3. Verify the timer is active:
   ```bash
   systemctl list-timers musicstream-youtube-cookie-sync*
   # Should show NEXT run time and LAST PASSED
   
   # Manual test:
   sudo systemctl start musicstream-youtube-cookie-sync.service
   # Should log: "YouTube cookie sync: cookies=43 changed=True"
   ```

4. Verify cookies are working:
   ```bash
   curl -s -H "Authorization: Bearer $TOKEN" http://localhost:9079/health/deep | jq '.provider_limiter.providers.youtube'
   # Should show request_count > 0, failure_count = 0
   ```

**Troubleshooting:**

| Symptom | Cause | Fix |
|---------|-------|-----|
| Timer shows `failed (Result: resources)` | Service tried to run as root | Verify `User=bryan` in `.service` file |
| `No YouTube/Google cookies found` | Chrome not signed into YouTube | Open the musicstream Chrome profile and sign in |
| `CDP endpoint did not provide WebSocket URL` | Chrome not running or CDP not listening | `systemctl --user status musicstream-youtube-chrome.service` |
| `bot_challenge` errors in daemon logs | Cookies expired or invalid | Run sync manually, then restart daemon |
| `203/EXEC` error | `%h` variable expanding to `/root` | Use absolute paths in ExecStart (fixed in repo) |

**Monitoring:**

Add to your monitoring checklist:
```bash
# Check cookie sync timer is active (run weekly)
systemctl list-timers musicstream-youtube-cookie-sync* | grep -q "NEXT" || echo "WARNING: Cookie timer not installed"

# Check for bot_challenge in last 24h (run daily)
docker logs musicstream-daemon 2>&1 | grep -c "bot_challenge" | xargs -I{} sh -c 'test {} -gt 0 && echo "WARNING: {} bot_challenge errors"'
```

### Worker concurrency ramp

`uvicorn --workers 1` and `MAX_CONCURRENT_WORKERS` are different controls. Keep
`uvicorn --workers 1` fixed. Raise `MAX_CONCURRENT_WORKERS` only during an explicit
throughput test, and do not jump straight to 12.

Recommended ramp:

1. Baseline current throughput for 15-60 minutes with `/api/musicstream/burn-rate` and
   the SQL checks above.
2. Set `MAX_CONCURRENT_WORKERS=2` during a planned change window, recreate only the
   daemon, and watch for at least 60 minutes.
3. If there are no new stale `downloading` rows, 429/circuit-breaker spikes, or Spotify
   lockouts, try `3`, then `4`.
4. Treat `3-4` as the normal ceiling until a longer burn-in shows clean stale-row and
   circuit-breaker behavior. Do not use `6-12` as a first ramp target.

T0 librespot must remain single-flight. T1 SpotiFLAC should stay conservative while
pinned to the current synchronous dependency. T2/T4/T5 are the best candidates for
modest parallelism, bounded by the existing service throttles.

---

## 5. Restart / recovery behaviour (P0-1 / P0-2)

- **On boot**, `reset_orphaned_downloads(all_rows=True)` resets ALL `status='downloading'`
  rows to `pending` before any sweep (safe under `--workers 1`). No queue slot leaks on restart.
- **On shutdown**, lifespan signals the sweeps to stop and resets in-flight `downloading`
  rows to `pending`. `stop_grace_period: 30s` gives uvicorn time to run this before SIGKILL.
- Net: a restart never permanently strands tracks in `downloading`.

```bash
# Preview stale rows before any live cleanup:
docker exec musicstream-postgres psql -U musicstream -d musicstream \
  -c "SELECT id, title, artist, claimed_at, heartbeat_at, updated_at, claim_owner, file_path
      FROM tracks
      WHERE status='downloading'
        AND COALESCE(heartbeat_at, updated_at) < now() - interval '30 minutes'
        AND file_path IS NULL
      ORDER BY COALESCE(heartbeat_at, updated_at) ASC;"

# Safe live reset for one confirmed stale row. Replace <TRACK_ID>.
docker exec musicstream-postgres psql -U musicstream -d musicstream \
  -c "UPDATE tracks
      SET status='pending',
          claimed_at=NULL,
          heartbeat_at=NULL,
          claim_owner=NULL,
          daemon_run_id=NULL,
          updated_at=now()
      WHERE id=<TRACK_ID>
        AND status='downloading'
        AND COALESCE(heartbeat_at, updated_at) < now() - interval '30 minutes'
        AND file_path IS NULL
      RETURNING id, title, artist, status, heartbeat_at, updated_at;"

# Requeue failed tracks:
curl -X POST -H "Authorization: Bearer $TOKEN" http://localhost:9079/api/musicstream/tracks/reset-failed
```

**Never** run `UPDATE tracks SET status='pending' WHERE status='downloading'` while the
daemon is live. That can reset a fresh active row and cause double-claims or duplicate
external-drive writes. Use the guarded single-row reset above, or restart the daemon
and let boot recovery reset in-flight rows before workers start.

---

## 6. Backups

```bash
ls -lt backups/*.sql.gz backups/*.sql                  # newest first; at most two retained, pg_dump'd (gzip) daily at 05:00 + on boot
bash scripts/verify_backup_restore.sh                   # scratch-restore check: expected tables and nonempty tracks (run monthly)
```
> The daemon's `pg_dump` is v17 while the server is v16, so dumps carry cosmetic v17
> directives (`\restrict`, `SET transaction_timeout`); restore with `psql` WITHOUT
> `ON_ERROR_STOP` (they warn but skip) — `verify_backup_restore.sh` does this and asserts
> on restored row counts. A successful check marks the dump verified; it checks basic restoreability, not logical completeness. Restores remain operator-controlled.

Manual restore to a fresh server:
```bash
gzip -dc backups/musicstream_<TS>.sql.gz | psql -U musicstream -d musicstream   # legacy: psql ... < backups/musicstream_<TS>.sql
```

---

## 7. Scheduled jobs (APScheduler, SGT)

`spotify_sync` every 15min · `saved_albums_sync` every 6h · `followed_artists_sync` Sun 06:00 ·
`liked_artists_expand` daily 02:00 · `download_pipeline` every 4h (00:00, 04:00, 08:00,
12:00, 16:00, 20:00) · `stale_download_requeue` every 15min · `lb_discovery` daily 04:00 ·
`lb_history_sync` daily 04:30 ·
`integrity_check` Wed/Sun 05:00 · `db_backup` daily 05:00 · `backup_restore_verify` monthly on
day 1 at 06:00 · `download_attempt_prune` daily 05:30 · `token_probe` hourly · `upgrade_pass`
Sat 02:00 · `discover_weekly` daily 06:30 · `ytdlp_update` daily 07:00 (PyPI drift check only — logs a
warning to bump the `requirements.txt` pin and rebuild; it no longer pip-installs) · `tracemalloc_dump` hourly.
`orphan_file_inventory` runs every `ORPHAN_INVENTORY_INTERVAL_DAYS` days (default 7); set the
environment variable to another positive number to change the interval. All interval jobs use
APScheduler intervals from scheduler startup. Cron jobs use Asia/Singapore time. `misfire_grace_time=3600`
covers delayed jobs while the process is running; the default in-memory store does not replay jobs
missed while the daemon is stopped.
`/admin/cleanup-orphans` and `/admin/cleanup-invalid-tracks` are distinct,
token-protected maintenance operations. Both default to dry run; neither follows
symlinks or deletes outside `MEDIA_DIR`.

### Host-scheduled watchdogs

`scripts/musicstream_self_heal.ps1` is the Windows host watchdog. It waits for
Docker Desktop, starts the `C:\musicstream` Compose project (postgres + daemon),
restarts unhealthy musicstream containers, checks deep health, repairs stale
downloads, and logs to `logs/self_heal.log`.

Install or refresh the scheduled task:
```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\musicstream_self_heal.ps1 -InstallTask
```
If Task Scheduler denies registration, the installer falls back to the current
user's Startup folder and copies both `Musicstream_Startup.bat` and
`Musicstream_SelfHeal_Loop.cmd`.

Run one recovery pass manually:
```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\musicstream_self_heal.ps1 -Once
```

The older stuck-download alert-only watchdog can still run from the Startup folder:
```bat
@echo off
"C:\Program Files\Git\bin\bash.exe" -lc "while true; do /c/musicstream/scripts/watchdog_stuck_downloads.sh; sleep 600; done"
```
- `scripts/musicstream_self_heal.ps1` -- starts/repairs the stack (postgres + daemon), restarts unhealthy containers, and repairs stale downloads.
- `scripts/watchdog_stuck_downloads.sh` -- alerts if tracks sit in `downloading` >30min (silent otherwise).
- `scripts/verify_backup_restore.sh` -- monthly restore check.

---

## 8. Troubleshooting

| Symptom | Action |
|---|---|
| Tracks stuck `downloading` | Restart daemon (boot reset requeues). Check `watchdog_stuck_downloads.sh` log. |
| No downloads happening | Authenticated `/health/deep` → is `scheduler_running`? Check `docker logs musicstream-daemon`; circuit breakers (authenticated `/api/musicstream/metrics`). |
| Spotify account locked (1–2h) | librespot single-flight violated — confirm `--workers 1`, never run parallel librespot. Wait it out. |
| yt-dlp broke "overnight" | A pinned backend needs a deliberate bump — see `requirements.txt` pins + Dependabot PRs. |
| `ModuleNotFoundError: src.models` from alembic | `migrations/env.py` sys.path bootstrap missing — should be present (P1-1). |
| OAuth "needs_auth" loop | Token file not writable — entrypoint chmods it; re-auth via `/auth/spotify/login`. |
| Backlog ETA | `curl -H "Authorization: Bearer $TOKEN" http://localhost:9079/api/musicstream/burn-rate`. If too slow, follow the `MAX_CONCURRENT_WORKERS` ramp above: `2`, then `3-4`; do not jump to `12`. |

Logs: `docker logs musicstream-daemon` (console) and `./logs/musicstream.log` (+ `errors.log`).
The file logger self-heals via a 60s watchdog after uvicorn's dictConfig wipes handlers.

---

## 9. Boot autostart
The whole stack autostarts via the self-heal scheduled task and the
Startup-folder `.bat` wrapper (see `scripts/Musicstream_Startup.bat`).

### Linux systemd

For a Linux host, use `systemd/musicstream-compose.service` as a template.
Set its `WorkingDirectory` to this checkout, then install and validate it:

```bash
sudo install -m 0644 systemd/musicstream-compose.service /etc/systemd/system/
sudo systemctl edit --full musicstream-compose.service  # set WorkingDirectory
sudo systemd-analyze verify /etc/systemd/system/musicstream-compose.service
sudo systemctl daemon-reload
sudo systemctl enable --now musicstream-compose.service
```

The unit requires Docker and the configured music mount. It starts Compose only
after those are available and runs `docker compose stop` at shutdown, preserving
the daemon's 30-second drain. The daemon additionally rejects `/media` unless
the mounted volume contains `.musicstream-ready` and is writable by `musicstream`.
Create that empty marker once on the verified music volume; never create it in a
host-directory fallback. A failed marker or dependency check exits non-zero so
Docker's `unless-stopped` policy can retry safely.

---

## 10. Production deployment checklist

Run this checklist after every deployment to a new or rebuilt Linux host:

```bash
# Run the automated verification script
./scripts/verify_youtube_cookie_setup.sh
```

### Manual checklist

| Step | Command | Expected |
|------|---------|----------|
| 1. Docker containers running | `docker ps` | `musicstream-daemon`, `musicstream-postgres`, `musicstream-yt-pot-provider` all `Up (healthy)` |
| 2. Health check | `curl -s http://localhost:9079/health` | `{"status":"ok","db":true}` |
| 3. Deep health | `curl -s -H "Authorization: Bearer $TOKEN" http://localhost:9079/health/deep` | `status: ok`, `scheduler_running: true`, `reasons: []` |
| 4. Downloads active | `curl -s -H "Authorization: Bearer $TOKEN" http://localhost:9079/health/deep \| jq .download_liveness` | `downloading > 0` or `success_1h > 0` |
| 5. YouTube cookies | `systemctl list-timers musicstream-youtube-cookie-sync*` | Timer shows `NEXT` run time |
| 6. Cookie freshness | `ls -la ~/Projects/musicstream/cookies.txt` | File modified <24h ago |
| 7. No bot_challenge | `docker logs musicstream-daemon 2>&1 \| grep -c bot_challenge` | Returns `0` or low count |
| 8. Compose autostart | `systemctl is-enabled musicstream-compose.service` | `enabled` |

### Common deployment oversights

These issues have caused production failures in the past. Verify each one:

1. **YouTube cookie timer not installed** — Downloads fail with bot_challenge after ~24h
   - Fix: See [YouTube cookie setup](#youtube-cookie-setup-required-for-tier-24)
   - Verify: `./scripts/verify_youtube_cookie_setup.sh`

2. **Wrong DATABASE_URL driver** — SQLAlchemy 2.x defaults to psycopg (v3), but we install psycopg2-binary
   - Fix: Ensure `DATABASE_URL=postgresql+psycopg2://...` in docker-compose.yml
   - Symptom: `ModuleNotFoundError: No module named 'psycopg'`

3. **Multiple uvicorn workers without external scheduler** — Duplicate cron jobs
   - Fix: Prod runs `--workers 2` with `SCHEDULER_EXTERNAL=1` on the daemon and the standalone `scheduler` service (T2). Ensure both are up; the scheduler holds a PG advisory lock.
   - Symptom: Duplicate cron jobs, Spotify account lockouts

4. **Missing `.musicstream-ready` marker** — Daemon rejects `/media` mount
   - Fix: `touch /media/seagatefatgreenNADD1400music/music/.musicstream-ready`
   - Symptom: Daemon exits with `media_ready=false`

5. **Chrome not signed into YouTube** — Cookie sync finds no cookies
   - Fix: Open `musicstream-youtube-chrome.service` Chrome window and sign in
   - Symptom: `No YouTube/Google cookies found in the configured CDP browser`

## Memory limits (T9, 2026-12-14)

Caps are sized from recorded peaks in `.agents/STATE.md` history (daemon RSS 754 MiB at the old 1 GiB cap before the raise to 2 GiB; Postgres self-OOMed at 128M/256M/512M as the library grew to ~450k tracks). Current caps: daemon 2048M, scheduler 2048M (it now runs the download pipeline), tier0 1024M, postgres 1G. Re-profile before changing: set `TRACEMALLOC_ENABLED=1` for a soak week and read `logs/tracemalloc.jsonl`, or watch `docker stats` during a full pipeline pass. The pending-sweep partial index (`ix_tracks_pending_id`, migration 0018) removed the sort over the pending set that contributed to Postgres memory pressure.
