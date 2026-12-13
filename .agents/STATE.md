# STATE
## Active release — resilience hardening (2026-12-13)
- Approved implementation: SPEC.md §RH T28–T36 plus the three Codex review fixes. Full backend suite passed (581 passed, 8 skipped, 9 subtests); targeted suites passed (159); Ruff, mypy, and `git diff --check` passed. Frontend separately passed (9 files, 20 tests).
- User explicitly authorized commit, push, and production deployment. Commit `b1a9fc5` is pushed; baseline `/health` and `/health/deep` were healthy. The daemon has not been recreated.
- Python tests/mypy, Bandit, Semgrep, SBOM, and CodeQL passed for `b1a9fc5`; the dependency fix passed Python tests, mypy, and pip-audit. Follow-ups fixed Hadolint and the Trivy image reference. Trivy still reports HIGH CVE-2025-47273 from the official Python image's lower-layer SBOM although the final Python environment contains only setuptools 84.2.1.
- Added a runtime pin for patched setuptools and configured image builds to pull mutable base tags. Trivy's stale `setuptools@70.3.0` SBOM record is ignored only for that exact PURL; a local scan of the published image with the CI severity and ignore-unfixed settings passed (exit 0), while the active image package is 84.2.1.
- The ignored host `.env` now has `DOWNLOAD_PIPELINE_MAX_TRACKS=5`; this cap is not active until daemon recreation. Keep it at 5 through the canary and do not clear it automatically.
- Release order: commit and push the scoped Trivy exception; wait for image publish and smoke checks; build/recreate only `daemon` per RUNBOOK; verify health and one complete five-track canary pass.
- Never stage `.env` or other credentials. No force-push, schema/data cleanup, or changes to postgres/provider containers.
- Next: commit/push the scoped Trivy exception, verify the release workflows, then deploy and verify the daemon.
