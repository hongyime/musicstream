# STATE
## Active release — resilience hardening (2026-12-13)
- Approved implementation: SPEC.md §RH T28–T36 plus the three Codex review fixes. Full backend suite passed (581 passed, 8 skipped, 9 subtests); targeted suites passed (159); Ruff, mypy, and `git diff --check` passed. Frontend separately passed (9 files, 20 tests).
- User explicitly authorized commit, push, and production deployment. Commit `b1a9fc5` is pushed; baseline `/health` and `/health/deep` were healthy. The daemon has not been recreated.
- The candidate publish, pinned-dependency verification, Trivy scan, and cleanup all passed on `0e0830d`; post-build smoke failed because its temporary media directory lacked the required `.musicstream-ready` marker.
- The smoke fixture now has its marker, but the next run exposed that the mounted temp directory was not writable by the container's non-root musicstream user.
- Adjusting permissions on this isolated runner-only temp directory; then push and require the complete publish/smoke workflow to pass before production recreation.
- Added a runtime pin for patched setuptools and configured image builds to pull mutable base tags. Trivy's stale `setuptools@70.3.0` SBOM record is ignored only for that exact PURL; a local scan of the published image with the CI severity and ignore-unfixed settings passed (exit 0), while the active image package is 84.2.1.
- The ignored host `.env` now has `DOWNLOAD_PIPELINE_MAX_TRACKS=5`; this cap is not active until daemon recreation. Keep it at 5 through the canary and do not clear it automatically.
- Release order: commit and push the smoke permissions fix; wait for image publish and smoke checks; build/recreate only `daemon` per RUNBOOK; verify health and one complete five-track canary pass.
- Never stage `.env` or other credentials. No force-push, schema/data cleanup, or changes to postgres/provider containers.
- Next: commit/push the smoke permissions fix, verify the release workflows, then deploy and verify the daemon.
