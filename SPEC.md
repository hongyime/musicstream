# musicstream SPEC

## §S Status

P1 ✓ complete. P2 started. W3a (T12–T18) ✓ complete 2026-08-25 — see §W3. W3b pending. §W4 approved 2026-12-13; T37–T41 done.

## §D Done (P1)

- `POST /admin/validate-invalid-tracks` ✓
- `POST /admin/cleanup-invalid-tracks` ✓
- `GET /api/artwork-report` ✓
- `src/ingestion/artwork_checker.py` — embedded art check helper ✓
- `tests/conftest.py` — centralized fixtures ✓
- baseline test fixes: `MAX_CONCURRENT`, fixture isolation, SpotiFLAC cond. tests ✓
- `POST /api/refresh-artwork` ✓ (P2 started)

## §I Interfaces

```
api: POST /admin/validate-invalid-tracks → {checked, updated, marked, errors}
api: POST /admin/cleanup-invalid-tracks?dry_run=true → {deleted:0, dry_run:true, inventory}
api: POST /admin/cleanup-orphans?dry_run=true → same inventory response   ! report-only
api: GET  /api/artwork-report           → {tracks_with_cover_art_url, tracks_without_cover_art_url, tracks_without_embedded_art, missing_by_album[], missing_by_artist[]}
api: POST /api/refresh-artwork          → mode=missing|all, limit=n, dry_run?=1
```

## §V Invariants

```
V1: validate-invalid → cleanup; never cleanup without prior validate pass
V2: cleanup predicate ! only rows with explicit invalid marker
V3: spotdl HTTP mode behind flag; CLI fallback always available
V4: ∀ artwork refresh → dry_run first option; no silent overwrites
V5: ∀ batch spotdl → track↔file mapping by subdir/manifest; ⊥ fuzzy filename match
V6: admin endpoints ? token gate if token configured
```

## §T Tasks

| id  | status | task                                    | cites     |
|-----|--------|-----------------------------------------|-----------|
| T1  | x      | invalid-data validate endpoint          | V1,V2     |
| T2  | x      | invalid-data cleanup endpoint           | V1,V2,V6  |
| T3  | x      | artwork-report endpoint                 | §I        |
| T4  | x      | embedded artwork check helper           | V4        |
| T5  | x      | baseline test fixes                     | §F        |
| T6  | x      | refresh-artwork endpoint                | V4        |
| T7  | x      | integration tests (daemon live)         |           |
| T8  | x      | dashboard artwork card                  | §I        |
| T9  | x      | spotdl batch PoC (behind flag)          | V3,V5     |
| T10 | x      | folder.jpg generator                    | V4        |
| T11 | x      | spotdl HTTP service PoC (behind flag)   | V3        |

## §P Plan

### P2 (next)
- T7: integration tests — start daemon, hit all 4 endpoints ✓
- T8: dashboard `/` → artwork card; link report; button → refresh (manual only; ⊥ auto) ✓
- T9: spotdl batch PoC (CLI array mode) ✓
- T10: folder.jpg generator ✓
- T11: spotdl HTTP service PoC (behind flag) ✓

### P3 → superseded by §W3 (see EOF)

## §F Test Failures → Fixes

| id  | file                        | cause                                      | fix                                                   |
|-----|-----------------------------|--------------------------------------------|-------------------------------------------------------|
| F1  | `tests/test_downloader.py`  | `MAX_CONCURRENT` hardcoded old value       | `int(os.environ.get("MAX_CONCURRENT_WORKERS", "4"))`  |
| F2  | fixture isolation           | session rollback missing; uri collisions   | centralize `tests/conftest.py`; rollback before close |
| F3  | SpotiFLAC tests             | stale vs `ENABLE_TIER1=false`              | `xfail`/`skip` when tier1 disabled                    |
| F4  | scraper mocks               | `spotipy.cache_handler` patch path wrong   | patch import path used by module under test            |

## §A Acceptance

```
A1: invalid rows
  checked_count = actual invalid count in DB
  Spotify exists → metadata patched
  Spotify ⊥ → explicit marker set; optional delete

A2: artwork
  GET /api/artwork-report → stable JSON schema
  POST /api/refresh-artwork updates subset; tags intact
  ⊥ crash on missing/readonly files

A3: tests
  targeted suite green
  `python main.py validate` green

A4: spotdl batch PoC
  ⊥ event-loop regression
  Tier3 throughput > current CLI baseline
  rollback via env flag
```

## §R Risks

| risk                                    | mitigation                              |
|-----------------------------------------|-----------------------------------------|
| Spotify/artwork API rate limits         | flags + dry-run first                   |
| heavy I/O during artwork refresh        | limit=n param; dry_run                  |
| false-positive delete in cleanup        | narrow SQL predicate; V1 gate           |
| batch track→file mapping errors         | subdir/manifest; V5                     |
| spotdl HTTP mode ops burden             | PoC only; CLI always fallback; V3       |

## §E Env

```
env: SPOTDL_SERVICE_URL   ? HTTP mode URL
env: SPOTDL_MODE          ? cli|http  default=cli
env: MAX_CONCURRENT_WORKERS ! int default=4
env: ENABLE_TIER1         ? bool
```

## §N Next

Start T7 (integration tests): start daemon → smoke all 4 new endpoints → then T8 dashboard.

---

# §W3 Wave 3 — Discovery Parity, Quality Cutoff & Portability

Scope locked with owner 2026-08-24:
- **$0 hard constraint** — no paid services or keys anywhere in the wave. Qobuz (paid) tier is moot ⇒ default quality cutoff is mp3_320.
- **Download-chain only; Plex removed entirely 2026-09-27.** Previously demoted to an optional push target (T16); now deleted outright along with multi-scrobbler and Tailscale-for-Plex-access (see V23). Playback happens in whatever player the owner uses. (No playlist files are created — removed 2026-12-14 by owner decision; only individual track files are downloaded.)
- **Player compatibility:** some players ⊥ FLAC + FLAC file size concern ⇒ QUALITY_CUTOFF default mp3_320; FLAC strictly opt-in via env.
- Dashboard remains the ops/download-status surface; a read-only Library tab is added to it (no playback server work).
- Failure alerting is REQUIRED: post-run webhook summaries + immediate failure alerts + Spotify-token early warning.

## §W3.I Interfaces

```
api: POST /api/musicstream/tracks/{id}/block     → {id, blocked: true}    ! token
api: POST /api/musicstream/tracks/{id}/unblock   → {id, blocked: false}   ! token
api: GET  /api/musicstream/library?q&artist&album&format&status&page&page_size
                                                 → {items[], total, page, page_size}
api: POST /api/musicstream/discover-weekly       → {playlists:[{name, entries, resolved_local, queued_missing}]}   ! token
env: QUALITY_CUTOFF       ? mp3_320|flac     default=mp3_320
env: KEEP_FLAC_MASTER     ? bool             default=false   # only meaningful when cutoff=mp3_320 and a FLAC was acquired
env: WEBHOOK_URL          ? URL              Discord-compatible JSON POST (Discord webhook URL or ntfy URL); empty=off
env: NOTIFY_ON            ? failures|all|none  default=failures
env: AUTO_BLOCK_THRESHOLD ! int              default=6   # consecutive full-chain failed passes before auto-block
env: TOKEN_WARN_HOURS     ? int              default=48
```

## §W3.V Invariants

```
V7  blocked tracks are inert: skipped by downloader, reset-failed, integrity auto-requeue,
    and discovery ingest; reanimated only by explicit unblock
V8  modeless (Plex removed, m3u export removed 2026-12-14 by owner decision)
V9  discovery rows deterministic+idempotent: spotify_uri=`lb:recording:{mb_recording_id}`;
    never mutate Spotify-sourced rows; dedupe on (artist,title,duration±5s) before insert
V10 stored format respects cutoff: cutoff=mp3_320 ∧ FLAC acquired → transcode mp3@320 (ffmpeg),
    delete intermediate unless KEEP_FLAC_MASTER=1
V11 upgrade-pass candidates = status∈{failed,downloaded} ∧ format='mp3' ∧ method∉premium-tiers ∧ ¬blocked;
    ≤1 requeue per pass per track
V12 webhook delivery: 3 attempts, exponential backoff; final failure logged, never raises the run
V13 token age > TOKEN_WARN_HOURS ∧ refresh-fail → alert webhook + /auth/status degraded=true
```

## §W3.T Tasks

| id  | status | task                                                                   | cites      |
|-----|--------|------------------------------------------------------------------------|------------|
| T12 | x      | migration: tracks.blocked / blocked_reason / blocked_at                 | V7         |
| T13 | x      | downloader + reset-failed + integrity honor blocked; FE Blocked badge   | V7         |
| T14 | x      | auto-block at AUTO_BLOCK_THRESHOLD consecutive full-chain fails (attempt_count) | V7 |
| T15 | x      | m3u exporter + publish hook + BACKFILL: 2224 playlists → Y:/playlists w/ host-path translation (REMOVED 2026-12-14 by owner decision: no playlist files created) | V8 |
| T16 | x      | Plex push optional: skip when PLEX_URL unset/unreachable                | V8         |
| T17 | x      | webhook notifier: run summaries + failure alerts (+auto-block & integrity hooks) | V12 |
| T18 | x      | token early-warning: hourly probe + silent refresh (secret-aware) + degraded auth/status | V13 |
| T19 | x      | transcode-on-import hooked post-organise (both finalize paths); real-ffmpeg tests; failure keeps FLAC  | V10 |
| T20 | x      | bulk-UPDATE upgrade pass + Sat 02:00 cron + POST /upgrade-pass; UPGRADE_PASS_LIMIT=500 trickle cap (mass-requeue incident 2026-08-25 → restored) | V11,V7 |
| T21 | x      | DiscoverWeekly fetcher: /user/{u}/playlists (+/createdfor) + /playlist/{mbid} JSPF; real API shape is top-level `playlists` with nested `playlist.identifier` (payload-wrapped shape was a parser bug found 2026-12-13, fixed with Daily Jams kind) | V9 |
| T22 | x      | migration 0006 kind column; resolver MBID → fuzzy±5s → synthetic mb:{mbid} track (repo convention, not lb:recording:) via _ingest_recommendation(kind=…) | V9 |
| T23 | x      | Daily 06:30 cron (was Mon-only; daily is idempotent, catches Daily Jams + missed Mondays) + POST /discover-weekly; fixture-pinned offline tests | V8,V9 |
| T24 | x      | GET /library?q/artist/album/format/status/page — ILIKE search at personal scale (trgm idx deferred, not needed <150k rows) | §W3.I |
| T25 | x      | FE Library tab: debounced search + format/status filters + pager + Unblock on blocked rows | §W3.I,V7 |
| T26 | x      | FE Block button on failed rows + degraded-token banner from auth-status | V12,V7 |
| T27 | x      | Removed Plex Media Server, multi-scrobbler, and Tailscale-for-Plex entirely: docker-compose.yml plex:/scrobbler: services deleted, all PLEX_*/TAILSCALE_IP env vars removed, src/discovery/plex_playlists.py deleted, FileOrganiser Plex-refresh logic deleted, Track.plex_verified column dropped (migration 0008), self-heal Plex-port-fallback deleted; setup.bat/startup.bat/RUNBOOK.md/.gitignore/.dockerignore/README.md/PRD.md updated to match. Supersedes T16/V8. | V23        |

## §W3.P Waves

```
W3a (Do Now):        T12→T13→T14 · T15→T16 · T17 · T18          (independent lanes)
W3b (Do Next):       T19→T20 · T21→T22→T23 · T24→T25→T26        (cutoff BEFORE discovery downloads)
```

## §W3.A Acceptance

```
A-block : seed track attempt_count≥threshold → auto-blocked; reset-failed leaves it; unblock → pending
A-m3u   : removed 2026-12-14 (owner decision: no playlist/.m3u files are created)
A-hook  : local HTTP receiver gets {run_type, tracks_scraped, tracks_downloaded, tracks_failed, ...} at run end;
          receiver forced 500 → exactly 3 attempts then logged, run still succeeds
A-token : mocked expiring token + failing refresh → alert POST fired + GET /auth/status degraded=true
A-dw    : fixture JSPF of 5 entries (2 mbid-hits, 1 fuzzy-hit, 2 missing) → response {resolved_local:3, queued_missing:2};
          queued rows have spotify_uri LIKE 'lb:recording:%'; re-running POST is idempotent (no dup rows)
A-cutoff: stub FLAC-producing source w/ cutoff=mp3_320 → final artifact .mp3 @320k, no .flac left (KEEP_FLAC_MASTER=0)
A-upg   : ytm-sourced mp3 track → upgrade pass requeues exactly once; premium-sourced + blocked tracks untouched
A-lib   : q='bohem' returns matching page; artist/format/status filters compose; out-of-range page → empty items, stable total
```

## §W3.R Risks

| risk                                             | mitigation                                              |
|--------------------------------------------------|---------------------------------------------------------|
| LB playlist API shape drift                      | fixture-pinned JSPF tests; 429 backoff via existing rate_limiter |
| ffmpeg transcode CPU spikes                      | per-pass batch cap; reuse worker pool                    |
| fuzzy resolver false positives                   | duration ±5s gate + min artist/title similarity; log every fuzzy resolution |
| synthetic-uri collides w/ later Spotify ingest   | V9 dedupe check before insert                            |
| Plex removal breaks scrobbling (multi-scrobbler polls Plex) | **RESOLVED 2026-09-27** — Plex and multi-scrobbler were removed together, deliberately; scrobbling is no longer part of this project's scope (see V23). No replacement feed planned. |

## §W3.E Env

Update `.env.example` in the same PR as T15/T17/T19 (new vars listed in §W3.I). No new third-party API keys required — WEBHOOK_URL is a self-created Discord/ntfy URL.

## §V Operational regression guards

- V14: Automated endpoint integration tests use isolated test storage and the real ASGI routes without launching the production daemon, running migrations, loading live credentials, or reserving a fixed port.
- V15: At most one tracemalloc snapshot is processed at a time across baseline, scheduled and signal triggers; exclusions operate on aggregated statistics, not a duplicate per-allocation snapshot.
- V16: A blocked database health probe must leave the ASGI event loop available for other routes and signal callbacks; synchronous DB work runs in a worker thread.
- V17: Running Alembic in the daemon process must not disable its diagnostic logger.
- V18: RSS history and SIGUSR1 dumps remain available with heap tracing disabled, without allocating a tracemalloc snapshot.
- V19: Blocking SQLAlchemy route bodies run off the ASGI event loop; a held database call on any such route must leave `/health` responsive.
- V20: Dashboard track statistics use one grouped row-count query, preserving empty-library and all-status totals; row counts must permit the existing status index to serve them.
- V21: Startup and scheduled download passes share one process-wide nonblocking guard; an overlapping pass creates no additional downloader, and completion or failure releases the guard.
- V22: Successful-attempt time lookups used by deep health and burn rate have a partial timestamp index; queries must avoid scanning the full attempt history.
- V23: musicstream has zero Plex Media Server, multi-scrobbler, or Tailscale-for-Plex dependency: no `PLEX_*`/`TAILSCALE_IP` environment variable is read anywhere in `src/`, `docker-compose.yml` defines only `postgres` and `daemon` services, and `scripts/musicstream_self_heal.ps1` has no Plex-port-fallback logic. ListenBrainz discovery (CF recommendations + weekly playlists feeding the download queue) is unaffected and remains in scope.

Diagnostic JSONL contract: `ts` and `rss_mib` describe the sample before snapshot processing; `pid` and `uptime_s` identify its process lifetime; `traced_mib`, `traced_peak_mib` and `tracer_mib` distinguish the total tracked heap from profiler overhead. `top` contains up to 15 non-profiler leaf locations and is never a total-heap measurement. With `tracing_enabled=false`, heap totals are null and `top` is empty; RSS monitoring continues. Heap tracing remains opt-in via `TRACEMALLOC_ENABLED`.

## §B Bugs (backprop)

| ID | Bug | Root cause | Guard |
|---|---|---|---|
| B1 | Four endpoint tests fail waiting for daemon startup | Route tests inherited live DB/migrations, fixed-port startup and undrained child pipes; increasing retries retained the dependency. | V14; `test_endpoint_fixture_avoids_external_startup` plus HTTP/auth/validation checks |
| B2 | Diagnostic dumps stall and memory attribution is misleading | Per-trace filtering copies/scans snapshots under memory pressure, triggers may overlap, and flat top-15 values were mistaken for total heap stability. | V15; `tests/test_memory_diagnostics.py` and process/heap telemetry contract |
| B3 | Slow health probes also delay SIGUSR1 dispatch | An async health route performed blocking SQLAlchemy calls on the event-loop thread. | V16; `test_slow_health_probe_does_not_block_other_routes` |
| B4 | Signal receipts and dump progress disappear from logs | Alembic fileConfig disabled existing loggers, including musicstream.daemon. | V17; `test_migrations_preserve_daemon_diagnostic_logging` |
| B5 | Monitoring RSS requires a high-overhead profiler | Both signal registration and dump output were gated on heap tracing. | V18; untraced RSS/dispatch tests in `tests/test_memory_diagnostics.py` |
| B6 | Dashboard reads freeze health requests | Ten synchronous-I/O handlers were declared async, and statistics executed five separate counts. | V19/V20; held-DB route cases and mixed/empty statistics tests |
| B7 | Scheduled passes multiply download workers | APScheduler's per-job limit did not cover the independently launched startup pipeline. | V21; serial/concurrent overlap and failure-release tests |
| B8 | Deep health scans historical attempts on every probe | Successful-attempt timestamps lacked an index for range counts and latest-success lookup. | V22; query-plan tests and migration 0007 |
| B9 | OpenAPI snapshot omits auth metadata for a protected operation | `/api/artwork-report` gained its bearer dependency without regenerating the schema snapshot. | V33; `tests/test_openapi_snapshot.py` |
| B10 | WebSocket auth test fails under full-suite collection order | The test set an environment variable after `src.core.config` had captured its import-time token. | V34; `tests/test_websocket_smoke.py` patches the daemon token per test |
| B11 | Tier 0 attempts bypass intended inter-track rate pacing | The delay was after the pagination loop rather than between attempts. | V35; bounded-page sweep test asserts delay between attempts |
| B12 | Watchdog treats blocked/future-retry rows as runnable | Liveness used total pending status without applying downloader eligibility filters. | V36; liveness/alert/self-heal tests cover blocked and not-yet-due rows |
| B13 | Stale worker can commit organization metadata after claim loss | `preserve_claim` retained claim fields but organizer writes were not fenced by the expected owner. | V37; organizer stale-owner tests |

## §RH Resilience, Access & Release Hardening (APPROVED — 2026-12-12)

### Goal

Prevent a large or stalled download queue from holding the pipeline indefinitely,
protect library data on network-accessible deployments, and provide the
documented 14-day backup recovery window. Keep the existing single-daemon,
PostgreSQL, pinned-dependency, and resource-aware test design.

### Scope mapping

| Item | Source | Task |
|---|---|---|
| Bound each download run and resume from persisted queue state | Resilience recommendation 1 | T30 |
| Renew and safely reclaim worker leases | Resilience recommendation 2 | T31 |
| Bound provider HTTP calls | Resilience recommendation 3 | T32 |
| Bound subprocesses and clean up timed-out processes | Resilience recommendation 3 | T33 |
| Alert on stalled progress and restart only the daemon with a cooldown | Resilience recommendation 4 | T34 |
| Verify pinned image dependencies and run a small release canary | Resilience recommendation 5 | T35 |
| Keep frontend tests resource-aware | Resilience recommendation 6 | T36 |
| Restrict unauthenticated library/API access | Audit finding 1 | T28 |
| Keep a 14-day backup window | Audit finding 2 | T29 |
| Page the Tier 0 queue instead of loading it all at once | Audit finding 3 | T30 |

### Decisions for this draft

- Bind the published API to loopback by default. Remote use is supported through
  a trusted tunnel or proxy, with bearer authentication on application data
  routes. `/health` remains public for Docker; OAuth navigation/callback routes
  remain usable without an Authorization header.
- A successful daily backup set must retain at least one usable restore point
  for each of the most recent 14 UTC calendar days. Extra startup backups must
  not evict those daily points; failed or incomplete backups must not trigger
  pruning of the last known-good set.
- Cap one download-pipeline run at three hours, below its four-hour schedule.
  Stop at a batch boundary, leave untouched tracks pending, and let the next run
  resume from database state. Page the Tier 0 candidate query in bounded chunks.
- Use `DOWNLOAD_PIPELINE_MAX_TRACKS=5` for the release canary; remove that
  temporary cap only after the canary is reviewed and explicitly passes.
- Use the existing claim/heartbeat columns where possible. An active worker
  renews its lease at least every five minutes; a worker that lost ownership may
  not finalize or clear another worker's claim.
- Keep the existing two-worker Vitest limit and run the frontend suite apart
  from resource-heavy backend tests/builds on the self-hosted machine.
- Never upgrade yt-dlp inside a running container. The image must match the
  requirements pin, and a release uses a five-track canary before normal queue
  processing is enabled.

### Invariants

- V24: Host port 9079 binds to loopback by default. All library and operational
  data routes require a valid bearer token; `/health` and Spotify OAuth
  redirects/callbacks remain reachable without one.
- V25: When daily backups succeed, pruning preserves at least one complete,
  gzip-integrity-checked backup for each of the previous 14 UTC calendar days
  and separately preserves the latest restore-verified backup. Repeated
  backups within one day cannot displace another day's only restore point.
- V26: The Tier 0 sweep never materializes the full pending-track set in
  process memory; each query returns at most one bounded page.
- V27: A pipeline run stops admitting work at its three-hour deadline, waits
  only for the current bounded batch to finish, records partial results, and
  leaves all unclaimed work eligible for the next run.
- V28: A download claim has an owner and expiring heartbeat. Only its current
  owner can complete or release it; stale claims become reclaimable after
  expiry, while a renewed live claim is never reset.
- V29: Every provider HTTP call and subprocess in the download path has an
  explicit finite timeout. Timed-out subprocess trees are terminated and
  temporary artifacts are cleaned; thread cancellation is not treated as
  stopping blocked I/O.
- V30: With downloads enabled and eligible work pending, sustained stale
  progress raises an alert. Automatic recovery restarts only the daemon, only
  after repeated stale checks, and respects the existing restart cooldown.
- V31: The built image's yt-dlp version equals the exact requirements pin;
  runtime checks may report drift but never install or upgrade packages.
  Normal queue processing remains gated until the five-track canary is checked.
- V32: Vitest remains capped at two workers; the full frontend suite is run
  separately from heavy backend tests/builds on the self-hosted machine.
- V33: Every bearer-protected API operation exposes its Authorization header
  dependency in the OpenAPI schema and the committed schema snapshot.
- V34: WebSocket auth tests set the daemon's imported test token explicitly;
  valid, invalid, and missing-token assertions do not depend on test import order.
- V35: Tier 0 download attempts honor the configured inter-track delay across
  pagination boundaries; paging never turns the delay into a per-page pause.
- V36: Stale-progress alerts and recovery require at least one pending track
  that is unblocked and due for retry; total pending counts remain informational.
- V37: A download worker's expected claim owner is verified and fenced through
  organization metadata commit; a stale owner cannot mutate another owner's row.

### Tasks

| ID | Task | Files | Acceptance | Status |
|---|---|---|---|---|
| T28 | Protect API data and default network binding | `docker-compose.yml`, `src/daemon.py`, `scripts/musicstream_self_heal.ps1`, `frontend/src/services/api.ts`, `frontend/src/components/TokenPrompt.tsx`, `frontend/src/__tests__/TokenPrompt.test.tsx`, `tests/test_integration_endpoints.py`, `README.md` | Unauthenticated library/data requests fail; valid bearer requests succeed; `/health` and OAuth still work; Compose binds loopback by default; remote tunnel/proxy use is documented and authenticated. | done |
| T29 | Enforce the 14-day backup window | `src/core/config.py`, `src/core/tasks.py`, `.env.example`, `README.md`, `tests/test_backup_robustness.py` | Tests with multiple backups per day preserve one complete backup per UTC day for 14 days, protect the latest restore-verified backup, and prove the count limit cannot shorten the recovery window. | done |
| T30 | Bound pipeline runs and page Tier 0 work | `src/ingestion/downloader.py`, `src/core/tasks.py`, `src/core/config.py`, `.env.example`, `tests/test_downloader.py`, `tests/test_download_pipeline_overlap.py` | Query memory stays bounded on a large pending set; a run stops admitting work at its deadline or track cap, waits only for its bounded active batch, releases the pipeline lock, records partial counts, and a later run continues without skipping pending tracks. | done |
| T31 | Make download claims renewable and fenced | `src/ingestion/downloader.py`, `src/core/tasks.py`, `src/models.py`, `migrations/versions/`, `tests/test_downloader.py`, `tests/test_tasks.py` | Tests prove heartbeat renewal prevents reclaim, expiry permits one new owner, and an expired owner cannot commit completion or clear the new owner's claim. Add a migration only if existing claim fields cannot satisfy this contract. | done |
| T32 | Bound provider HTTP calls | `src/ingestion/`, `src/discovery/`, `src/core/tasks.py`, `tests/test_downloader.py`, `tests/test_spotify_transient_retry.py`, `tests/test_listenbrainz.py`, `tests/test_tagger.py`, `tests/test_lyrics.py` | Every provider HTTP boundary has finite connect/read deadlines; simulated hangs return within the deadline and leave no active claim or unhandled worker. | done |
| T33 | Bound subprocesses and clean up timed-out processes | `src/services/transcode.py`, `src/core/tasks.py`, `src/ingestion/downloader.py`, `tests/test_transcode.py`, `tests/test_backup_robustness.py` | Every subprocess has a finite deadline; timeout terminates its process tree, cleans temporary artifacts, and releases any associated claim. | done |
| T34 | Complete progress-based alert and recovery behavior | `src/core/tasks.py`, `src/daemon.py`, `scripts/musicstream_self_heal.ps1`, `src/core/config.py`, `tests/test_daemon_robustness.py` | Repeated stale-progress checks alert and restart only the daemon; empty/disabled queues do not restart; transient degradation and cooldown prevent restart loops. | done |
| T35 | Gate releases with image verification and canary | `.github/workflows/docker-publish.yml`, `Dockerfile.daemon`, `requirements.txt`, `src/core/tasks.py`, `src/core/config.py`, `.env.example`, `tests/test_dependency_pins.py`, `RUNBOOK.md` | CI proves the built image has the pinned yt-dlp version and no runtime upgrade path; the release procedure sets `DOWNLOAD_PIPELINE_MAX_TRACKS=5`, reviews that canary, and removes the cap only after an explicit pass. | done |
| T36 | Preserve resource-aware frontend validation | `frontend/vitest.config.ts`, `frontend/package.json`, `.github/workflows/ci.yml`, `frontend/src/__tests__`, `RUNBOOK.md` | `npm test` passes in an isolated run with at most two workers; frontend tests are not scheduled concurrently with the host's heavy backend test/build workload. | done |

### Verification

| Check | How |
|---|---|
| Backend regressions | `pytest tests/test_integration_endpoints.py tests/test_backup_robustness.py tests/test_downloader.py tests/test_download_pipeline_overlap.py tests/test_tasks.py tests/test_daemon_robustness.py` |
| Backend quality gates | `ruff check src tests` and `mypy src` |
| Frontend | `cd frontend && npm test`, then `npm run lint && npm run build` in a separate run |
| Image and rollout | CI inspects the built image's installed yt-dlp version; operator runs and reviews the five-track canary before enabling normal queue processing |
| Backup retention | Fixture backups across 15 UTC dates, including multiple same-day backups and verified markers; verify retained daily restore points and restore the newest verified dump |

### Risks

| Risk | Mitigation |
|---|---|
| Fourteen daily backups use more disk than the current two-copy policy | Measure compressed backup size and available disk before rollout; alert on backup failure and low space without deleting the last known-good backup |
| A three-hour run cap reduces work per scheduler tick | Measure real throughput during rollout; persisted statuses allow subsequent runs to continue |
| Lease expiry can race with a slow but live provider | Bound provider operations and fence every completion/release by claim owner |
| Auth changes can disrupt dashboard/OAuth flows | Keep `/health` and OAuth redirects public; add unauthenticated, invalid-token, and valid-token route tests before rollout |

# §W4 Research-Selected Reliability & Stewardship Gaps (APPROVED — 2026-12-13)

This draft specifies only gaps that remain after the research and code re-check.
The user approved implementation on 2026-12-13 and selected ListenBrainz
history import with 30-day retention; no playback-submission or Jellyfin
integration is included.

### §W4 Existing Coverage

- T30–T36 are complete and remain the source of truth for bounded downloads,
  fenced claims, provider/subprocess timeouts, progress watchdog recovery,
  image/canary verification, and frontend worker limits. Do not duplicate them.
- Monthly isolated backup restore verification already exists in
  `src/core/tasks.py::verify_backup_restore`, is scheduled by `src/daemon.py`,
  and is covered in `tests/test_backup_robustness.py`. Do not add a second
  restore drill; inspect and report the latest verification result.
- Existing ListenBrainz configuration is used for recommendation discovery.
  History import is a separate, read-only feature: manual endpoint plus a daily
  scheduled sync (04:30, `lb_history_sync`).
- Existing file SHA-256 and integrity checking should be reused for archive
  reporting; do not add a second hashing implementation.

### §W4.I Interfaces

```text
api: POST   /api/musicstream/listenbrainz-history/sync  → {run_id, status} ! token
api: GET    /api/musicstream/listenbrainz-history        → {items[], next_cursor} ! token
api: GET    /api/musicstream/listenbrainz-history/export?format=json|csv → file ! token
api: DELETE /api/musicstream/listenbrainz-history        → {deleted} ! token
ui: Listen history panel: explicit Sync, recent history, Export, Delete
cli: python -m src.scripts.archive_manifest --output PATH --max-tracks N --max-seconds S
     [--resume] [--diff PREVIOUS]
```

The history sync endpoint starts or resumes a persisted bounded job and returns
without holding the HTTP request open for the entire import. It uses the
configured ListenBrainz username and `GET /1/user/{user_name}/listens` for this
bounded 30-day query, using descending `max_ts` pages, the documented maximum
`count`, the existing rate limiter, and finite timeouts. The endpoint contract
was checked 2026-12-13:
https://listenbrainz.readthedocs.io/en/latest/users/api/core.html. Do not
request the full-history export or submit listens. If a maximum-size page ends
inside a same-second timestamp tie, the API's timestamp-only cursor cannot
prove that every event was fetched; mark the run incomplete and preserve prior
rows rather than silently skipping data or pruning history. Do not persist or
log tokens.

The archive command walks known `Track` rows in stable ID order, hashes files
with the existing streaming helper, and writes versioned JSONL. Entries contain
only a media-root-relative path, SHA-256, byte size, detected format, and
missing/error status. A checkpoint beside the output permits bounded resume.
Diff reports added, removed/missing, moved-same-content, and changed-content
entries. It never writes to media files or updates database records.

### §W4.V Invariants

- V38: Moving an orphan into quarantine never replaces an existing destination.
  A collision chooses another name atomically; any failed move preserves the
  original bytes and does not report success.
- V39: Provider attempts carry a nullable run ID, and a separate run-track
  outcome row is unique on `(daemon_run_id, track_id)`. Each admitted track
  resolves to exactly one `succeeded`, `failed`, or `interrupted` outcome;
  provider attempts remain separate evidence. Unattempted tracks get no row.
- V40: ListenBrainz history is fetched after an authenticated, explicit user
  sync request or by the daily scheduled sync (`lb_history_sync`, 04:30).
  Import is read-only: the application never submits listens.
- V41: Listen events have a deterministic source-event key with a database
  uniqueness constraint. Re-importing the same event is idempotent; local
  history rows contain only the fields needed for display, matching, and export.
- V42: The imported history window and retention period are exactly the most
  recent 30 days by UTC `listened_at`. Expiration is applied only after a sync
  completes; a failed/partial sync preserves prior valid rows and resumable
  progress. Authenticated deletion removes imported rows without changing
  `Track` or download state.
- V43: History sync pages with a finite per-request timeout, existing provider
  pacing, a persisted cursor, and a bounded job lifetime/page batch. A retry
  resumes safely and cannot duplicate rows or claim completion after an error.
- V44: Archive content identity is the SHA-256 of exact file bytes. A moved
  byte-identical file retains its content identity; changed, missing, or
  unreadable files are reported without automatic repair or deletion.
- V45: Each archive invocation is bounded by caller-supplied track and time
  limits, reads one file at a time, and can resume from a checkpoint. The last
  complete manifest remains intact if a run is interrupted or fails.
- V46: Archive manifests use sorted, versioned records and relative paths only;
  they contain no absolute host paths and require no paid API or external
  service.

### §W4.T Tasks

| ID | Task | Files | Acceptance | Status |
|---|---|---|---|---|
| T37 | Make orphan quarantine collision-safe | `src/ingestion/organiser.py`, `tests/test_organiser.py` | Fixed-time and concurrent destination collisions preserve every source byte stream under distinct names; injected move failures leave the source intact and are surfaced. | done |
| T38 | Link provider attempts to run/track outcomes | `src/models.py`, `src/ingestion/downloader.py`, `src/core/tasks.py`, `src/daemon.py`, `migrations/versions/`, `tests/test_downloader.py`, `tests/test_integration_endpoints.py` | Add a nullable run ID to out-of-run-compatible attempts and a unique run-track outcome table; existing job summaries count terminal outcomes. Tier-0 failure then tier-2 success yields two attempts and one success; worker loss resolves as interrupted; unattempted tracks remain absent. | done |
| T39 | Add bounded ListenBrainz history import and protected data API | `src/models.py`, `src/discovery/listenbrainz_history.py`, `src/core/config.py`, `src/daemon.py`, `migrations/versions/`, `tests/test_listenbrainz_history.py`, `tests/test_integration_endpoints.py` | Mocked API tests cover pagination, same-second page-boundary ambiguity (incomplete, no prune), rate pacing, timeout/error resume, duplicate events, 30-day expiry only after success, manual + daily-scheduled sync behavior, token redaction, export, and delete isolation. | done |
| T40 | Add the history panel and user controls | `frontend/src/App.tsx`, `frontend/src/services/api.ts`, `frontend/src/components/ListenHistoryPanel.tsx`, `frontend/src/__tests__/ListenHistoryPanel.test.tsx` | The panel supports explicit sync, recent rows, JSON/CSV export, and delete confirmation; loading, partial/failure, empty, and success states are tested. Existing bearer-auth and two-worker test conventions remain intact. | done |
| T41 | Add a bounded, resumable archive manifest reporter | `src/scripts/archive_manifest.py`, `src/integrity/checker.py`, `tests/test_archive_manifest.py` | Tests prove stable sorted output, moved-file identity, changed/missing/unreadable reporting, bounded resume, and preservation of the prior complete manifest on interruption. A local pilot records elapsed time and peak resource use before full-library adoption. | done |

### §W4.P Waves

```text
W4a: T37 · T38 · T39 · T41       (independent backend lanes)
W4b: T40 after T39               (UI consumes the protected history API)
```

### §W4.A Verification

| Check | How |
|---|---|
| Backend regressions | `pytest tests/test_organiser.py tests/test_downloader.py tests/test_listenbrainz_history.py tests/test_integration_endpoints.py tests/test_archive_manifest.py` |
| Backend quality gates | `ruff check src tests` and `mypy src` |
| Frontend | `npm --prefix frontend test -- --reporter=dot`, then `npm --prefix frontend run lint` and `npm --prefix frontend run build` in a separate run |
| Database migration | Apply and reverse the new migration against the disposable test database; verify uniqueness, nullability, retention, and foreign-key behavior |
| Manual history flow | With a mocked ListenBrainz response, explicitly sync, resume an interrupted run, export, and delete; verify there are no external writes |
| Archive pilot | Run against a caller-selected small local library subset; record elapsed time, CPU/RAM, file errors, resume behavior, and whether the daemon remains responsive |

### §W4.R Risks

| Risk | Mitigation |
|---|---|
| Listening history is sensitive personal data | Require authenticated explicit sync; store only required fields; enforce 30-day retention; provide export/delete; never log tokens or raw payloads |
| Backfill takes too long or service rate limits | Use bounded pages, existing pacing/timeouts, persistent cursor, clear partial status, and idempotent resume |
| Hashing competes with active downloads or stresses storage | Single-file streaming, caller-provided track/time limits, interruptible checkpoints, and a measured pilot before full-library use |
| Content hashes and relative paths expose library details if shared | Keep output local and user-controlled; never upload manifests automatically; exclude absolute paths and unrelated metadata |

# §BL Backlog — wanted, not scheduled (2026-12-27)

Bryan wants these built, later. Do not start one without his go-ahead. Re-check the code before building: "missing" below comes from a quick search, not an audit. Detail for most items: `docs/research/10-musicstream-competitive-upgrade-proposal.md`.

| ID | Item | Today | Done when | Status |
|---|---|---|---|---|
| BL1 | Scrape cursor/resume | Cursors held in memory (`src/ingestion/scraper.py`) | An interrupted sync resumes from the last page; no missing or duplicate tracks | deferred |
| BL2 | Manual-job idempotency keys | Jobs persist; no same-key dedupe found (`src/daemon.py`) | Same key submitted twice creates one job with one final state | deferred |
| BL3 | Scheduler per-job outcomes | Scattered in `DaemonRun.notes` | Every scheduled job shows last status and duration | deferred |
| BL4 | Recommendation provenance | `mb:{mbid}` dedupe only | Each recommended row records its source; known tracks are not enqueued | deferred |
| BL5 | Unified status surface (N1) | Pieces exist, no aggregate | One authenticated read-only view: last run, backlog age, per-tier counters, limiter/breaker state, backup age, container memory; a missing source shows "unknown", never zero | deferred |
| BL6 | Labeled match-quality fixtures (N2) | None | Table-driven tests reproduce every accept/reject label; generated stubs only, no copyrighted audio. Required before any tier2 threshold tuning | deferred |
| BL7 | Resumable integrity scans (N3) | Archive manifest resumes; integrity runs keep no cursor | A killed scan resumes and skips completed files; it pauses under download load | deferred |
| BL8 | Provenance-first library | None | Each organised file has a manifest row: source tier, match score, checksum, tagging inputs. Needs BL5 to pay off; spike on 100 files first | deferred |
| BL9 | Per-feature uptime counters | Unknown | Each feature reports its own uptime | deferred |

Also in the proposal and still open: stronger local match verification (research), stable production cohorts, USB HDD I/O measurements, media restore evidence.
