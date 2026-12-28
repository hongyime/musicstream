# Specs: tier recovery and throughput (2026-12-19)

Status: DONE (all four, 2026-12-21) — S1/S2/S3 tickets + S4 experiment implemented/decided; see STATE.md. S3's 24h split measured 2026-12-27 from local prod logs (98.3% all_rejected_score / 1.7% search_empty); tuning gated on N2 labeled fixtures. Author: opencode/Sisyphus. Repo: musicstream.

Live baseline this file grounds against (2026-12-19): backlog 1.16M pending;
downloads 16,880/7d (~2,411/day); ingestion ~12,037/day; daemon/scheduler/tier0 up
39-40h; 8 workers; YouTube limiter 3 inflight / 3s gap; full suite 623/624.

---

## S1 - Tier0: fake-stream seam + EBADF session recovery

### Problem
Every tier0 stream has failed with `[Errno 9] Bad file descriptor` since
2026-12-16 ~07:00 UTC (0/15,587 attempts on Dec 18; 22,223 EBADF log lines in
72h). The log shows a `ConnectionResetError: [Errno 104] Connection reset by
peer` before the EBADF era. In `src/ingestion/tiers/librespot.py` the OSError is
classified as `te.STREAM_ERROR`, and `librespot_session.reset_session()` is only
called when `is_auth_failure` is true - so the broken session singleton is never
dropped and every later track reuses the same dead fd. There is no test seam:
unit tests patch around the real stream path, so this class of bug is untestable
today.

### Goal
A stream read that raises EBADF (or a connection reset) fails exactly one
track, discards the session, and the next track streams on a fresh session -
proven deterministically by a fake-stream test.

### Non-Goals
- Changing the 5s inter-track sleep (Spotify audio-key ceiling).
- Credential/login handling; the pipelined encode pool; the timeout watchdog.

### Design
- Add `open_track_stream(session, spotify_uri)` in
  `src/ingestion/librespot_session.py`: resolves the lazily imported
  `_TrackId`/`_VorbisQuality`/`_AudioQuality`, loads the stream, returns it. The
  tier module calls this instead of touching librespot classes directly, so a
  test can monkeypatch one function.
- In `_tier0_stream`'s exception handler, treat `OSError` with
  `errno == EBADF` plus `ConnectionResetError`/`ConnectionAbortedError` as
  session-invalid: call `librespot_session.reset_session()`. Reason recorded
  stays `STREAM_ERROR` (the breaker must not read this as auth failure).
- New test file `tests/test_tier0_stream_seam.py` injects a fake session whose
  first stream raises `OSError(9)` and whose second stream yields bytes.

### Invariants
- V1: exactly one `reset_session()` per EBADF failure.
- V2: the existing kill-event/timeout suppression of attempt recording is
  unchanged.
- V3: `LIBRESPOT_SLEEP`/5s pacing untouched.

### Tasks
- T1: `open_track_stream()` - files: `src/ingestion/librespot_session.py`
- T2: EBADF/connection-reset classification -> `reset_session()` - files:
  `src/ingestion/tiers/librespot.py`
- T3: fake-stream regression test - files: `tests/test_tier0_stream_seam.py`
- T4: restart tier0 sidecar, watch 30 min live.

### Verification
| Check | How |
|---|---|
| Unit | `.venv/bin/pytest tests/test_tier0_stream_seam.py tests/test_downloader.py` |
| Lint/types | `ruff check src tests`; `.venv/bin/mypy src` |
| Live | EBADF lines stop growing; tier0 ok > 0 within the next daemon run |
| Yield | tier0 ok/attempt over 24h vs 0% baseline |

### Risks
- False-positive resets if Spotify returns EBADF for region gaps: the breaker
  and 30-min cooldown already bound churn; watch reset frequency in logs.
- Upside estimate (+1-2k tracks/day) assumes the pre-break 3-4 streams/min
  holds; validate over hours before believing it.

---

## S2 - Retire Tier1 (SpotiFLAC)

### Problem
Tier1 delivered 0 successes in 4,727 attempts over 7 days (`no_candidates` on
every probe). Its circuit breaker already sleeps it, but each wake-up still
costs claim time ahead of tier2. Owner said 2026-12-19 the listed options can
be tried (earlier "don't flip" is superseded); this spec is the documented way
to do it reversibly.

### Goal
Zero tier1 attempts in production for 24h, with the code and a canary path
retained, and no drop in tracks/hr.

### Non-Goals
- Deleting the SpotiFLAC module or its tests.
- Removing provider credentials/configuration.

### Design
Set `ENABLE_TIER1=false` in the host `.env` (gitignored) and recreate only the
daemon. The module stays importable; re-enabling is the rollback. Canary:
when someone wants to test recovery, temporarily set true for one run and read
`download_attempts` for `tier1_spotiflac`.

### Invariants
- V1: no code change in this spec.
- V2: tracks/hr (run_track_outcomes succeeded) not lower after 24h.

### Tasks
- T1: record 6h baseline ok/hr and tier1 attempts - evidence: psql queries.
- T2: edit host `.env` `ENABLE_TIER1=false`.
- T3: `docker compose up -d --no-deps --force-recreate daemon`.
- T4: after 24h verify 0 tier1 attempts and compare ok/hr.

### Verification
| Check | How |
|---|---|
| Attempts | `SELECT count(*) FROM download_attempts WHERE method='tier1_spotiflac' AND attempted_at > now()-interval '24 hours';` = 0 |
| Throughput | run_track_outcomes succeeded/24h >= baseline |
| Health | `/health` ok, `/health/deep` ok |

### Risks
- Losing the Deezer source if it recovers: canary covers it.

---

## S3 - Tier2: classify no_candidates before improving yield

### Problem
The 500 most recent tier2 failures are `no_candidates` 377 (75%),
`throttle_skip` 119 (24% - a limiter deferral, not yield loss), `content_miss`
4. 7d yield is 80.0% (18,412/23,001) but 24h is 69.1%. Logs show most tracks DO
get candidates (1-9, top score 126-138) and some candidates are skipped for
unknown duration, so `no_candidates` currently conflates "search returned
nothing" with "every candidate was rejected" - any fix before the split is a
guess.

### Goal
Every `no_candidates` attempt records one class: `search_empty`,
`all_rejected_duration`, `all_rejected_score`, `all_rejected_other`; a query
reproduces the split over the last 500.

### Non-Goals
- Changing matching thresholds or duration tolerance in this spec.
- Touching the limiter.

### Design
At the `no_candidates` sites in `src/ingestion/tiers/ytdlp.py` (search phase ~153,
~191, ~211; flat/tier4 ~459-495; pooled ~638-640) emit one structured log line
`tier2_nocand class=<enum> track=<id> searched=<n> rejected_dur=<n>
rejected_score=<n>`. No DB migration. The enum lives in `tier_errors.py` beside
the existing taxonomy.

### Invariants
- V1: logging only - attempt outcome stays `no_candidates`.
- V2: no new dependency.

### Tasks
- T1: enum + log lines - files: `src/ingestion/tier_errors.py`,
  `src/ingestion/tiers/ytdlp.py`
- T2: table-driven test of the classifier - files: `tests/test_score_youtube_candidate.py`
- T3: after 24h, run the split query and choose the follow-up fix (likely:
  probe unknown-duration candidates via yt-dlp metadata and keep the
  post-download duration check, or an alternate query order for
  `search_empty`).

### Verification
| Check | How |
|---|---|
| Unit | `.venv/bin/pytest tests/test_score_youtube_candidate.py` |
| Split | `docker logs musicstream-daemon --since 24h | grep tier2_nocand | awk ...` |

### Risks
- None to production behavior (log-only); the risk is misreading tiny samples.

---

## S4 - Worker count experiment (8 vs 10), gated on measurement

### Problem
8 workers run against a limiter of 3 inflight / 3s gap (cap ~1,200 starts/hr)
while observed tier2 attempts average ~209/hr and daemon CPU is 142% of 800% -
i.e., the limiter is not saturated and CPU is not the wall, but no measurement
ties worker count to tracks/hr. Raising workers blindly risks bot challenges.

### Goal
One pre-registered experiment that answers "8 or 10 workers?" with numbers.

### Non-Goals
- Changing `PROVIDER_LIMITER_YOUTUBE_*` (3 / 3s stay fixed).
- Touching tier0/tier1 in the same window.

### Design
Baseline: 3 consecutive runs (12h) recording per run: tier2 attempts, tier2 ok,
bot_challenge count, throttle_skip, 429 lines, daemon CPU/RAM, ok/hr. Then set
`MAX_CONCURRENT_WORKERS=10`, recreate daemon, repeat the same-length window.
Adopt 10 only if median ok/hr >= +15% AND (bot_challenge+429)/1k attempts
<= 2x baseline AND daemon RAM < 80% of its 2GiB cap.

### Invariants
- V1: limiter env unchanged in both windows.
- V2: same measurement queries for both windows.

### Tasks
- T1: save the query set - files: `.agents/handoffs/2026-12-19-tier-recovery-specs.md` (this file)
- T2: collect baseline 12h.
- T3: flip env + recreate daemon.
- T4: collect treatment 12h.
- T5: fill the decision table in `.agents/STATE.md` and keep or revert.

### Verification
| Check | How |
|---|---|
| Baseline | table filled with 12h of run data |
| Decision | adopt/revert rule evaluated exactly as written above |

### Risks
- Bot challenges can hit the account: abort immediately if challenges > 2x
  baseline in the first hour.
