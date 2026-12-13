# STATE
## Active release — resilience hardening (2026-12-13)
- Approved implementation: SPEC.md §RH T28–T36 plus the three Codex review fixes. Full backend suite passed (581 passed, 8 skipped, 9 subtests); targeted suites passed (159); Ruff, mypy, and `git diff --check` passed. Frontend separately passed (9 files, 20 tests).
- User explicitly authorized commit, push, and production deployment. Baseline `/health` and `/health/deep` were healthy before deployment. No service changes have been applied yet.
- Local branch `main` was one upstream heartbeat commit behind; it has no source-file overlap with this work. Fast-forward before committing.
- Release order: commit and push to `main`; wait for CI, image publish, and image smoke checks; set the ignored host `.env` `DOWNLOAD_PIPELINE_MAX_TRACKS=5` (currently unset; config default is 0); build/recreate only `daemon` per RUNBOOK; verify health and one complete five-track canary pass. Keep the cap at 5 until an explicit successful canary review; do not clear it automatically.
- Never stage `.env` or other credentials. No force-push, schema/data cleanup, or changes to postgres/provider containers.
- Next: fast-forward, commit the reviewed changes, push, observe required workflows, then deploy and verify the daemon.
