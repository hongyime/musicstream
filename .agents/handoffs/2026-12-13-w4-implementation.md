# W4 Implementation Handoff

Date: 2026-12-13
Status: Approved; implementation in progress

Bryan approved `SPEC.md` §W4 and requested execution plus continuity notes for
another agent. Originally sequential without subagents; the takeover agent
parallelized the independent T40/T41 lanes. Bryan explicitly authorized
commit, push, and deploy in the takeover session. Do not change
already-completed T30–T36 or add a duplicate monthly restore drill.

## Plan and constraints

1. T37 / V38: make orphan quarantine collision-safe; preserve source bytes on
   any failed move.
2. T38 / V39: attach nullable daemon run IDs to provider attempts and add one
   terminal outcome per admitted run/track; summaries count outcomes, not
   fallback attempts.
3. T39 / V40–V43: add authenticated explicit ListenBrainz history sync and
   protected list/export/delete APIs; retain 30 days; never submit listens.
   The documented `max_ts` cursor is timestamp-only. A maximum-sized page
   ending within a same-second tie must remain incomplete and must not prune.
4. T40 / V40–V42: add the history panel controls and UI tests.
5. T41 / V44–V46: add a local, report-only, bounded/resumable archive manifest
   using existing streaming SHA-256 code; no media/database writes.

Preserve §W4.I shapes and all V38–V46 invariants. Follow existing project
patterns and tests. The full relevant tests and quality commands are listed in
`SPEC.md` §W4.A.

## Progress

- Approval/status transition completed: §W4 is APPROVED; T37–T38 are done and T39–T41 are pending.
- T37 complete: `src/ingestion/organiser.py` now uses an atomic hard-link no-replace move, falls back to exclusive file creation and streaming copy when hard links are unsupported, retries occupied names, and surfaces failures. `tests/test_organiser.py` covers timestamp collisions, injected link failure, and unsupported hard links.
- T37 verification: `.venv/bin/pytest -q tests/test_organiser.py` → 39 passed; `.venv/bin/ruff check src/ingestion/organiser.py tests/test_organiser.py` → passed. Initial system `pytest` lacked SQLAlchemy; the repository `.venv` is the correct test environment.
- T38 complete: migration `0015` adds `download_attempts.daemon_run_id` and `run_track_outcomes` with a unique run/track constraint. Provider attempts use the orchestrator run ID; completed passes create/update one outcome; stale claim recovery records `interrupted`; run counters are recalculated from unique outcomes.
- T38 verification: `.venv/bin/pytest -q tests/test_downloader.py tests/test_tasks.py tests/test_models.py` → 137 passed; targeted `ruff check` → passed; `.venv/bin/mypy src` → no issues in 38 files; `.venv/bin/alembic upgrade head --sql` → generated migration SQL through 0015.
- T39 implemented (Copilot session `114ea53b…`, continued by takeover agent after its quota stop): `src/discovery/listenbrainz_history.py` (bounded pages, rate pacing, retries, prune-only-on-completion, ambiguous-boundary partial), `ListenHistorySyncRun`/`ListenHistoryEvent` models, migration `0016`, authenticated sync/list/export/delete endpoints in `src/daemon.py`, `tests/test_listenbrainz_history.py` + integration test. Takeover decisions applied: fresh run supersedes an ambiguous partial (`create_sync_run`), source keys hash normalized fields only (not the raw payload), CSV export prefixes formula-leading cells with `'`. Verified: targeted tests pass, Ruff/mypy clean, disposable PG16 upgrade 0016 → downgrade −1 → re-upgrade.
- T40/T41 done by lead takeover (delegated lanes hung, cancelled): panel + 9 tests, archive manifest + 6 tests + pilot (0.020 s, 48.4 MiB peak on 3-file temp library). Full verification green (backend 605 passed, frontend 29 passed, Ruff/mypy clean, OpenAPI snapshot regenerated additive-only). Remaining: commit/push/deploy (Bryan authorized). Prod baseline in `.agents/STATE.md` (Alembic 0014).
- Existing tracked worktree changes before implementation were `.agents/STATE.md`,
  `.agents/JOURNAL.md`, and `SPEC.md`; implementation now also modifies
  `src/ingestion/organiser.py` and `tests/test_organiser.py`. The research
  proposal under `docs/` is intentionally ignored by Git.

## Next

T39 is done modulo the full-suite run. Land T40 (history panel; backend
contracts already in place) and T41 (archive manifest, independent), then run
the full §W4.A verification in `SPEC.md`, update statuses, and — per Bryan's
takeover authorization — commit, push, wait for CI publish/smoke, stop the
daemon, recreate only it on the exact CI digest, and verify Alembic 0016 +
health + resumed downloads against the prod baseline in `.agents/STATE.md`.
